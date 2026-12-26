"""Per-connection callback and cancellation framing."""

from contextlib import suppress
from dataclasses import dataclass, field
import os
import socket
from threading import Lock, Thread
import time

from contracts.ports.guard_contract import RpcApprovalRequest, TurnSandboxPolicy
from contracts.ports.runner_contract import PoolBinding, TurnRequest, TurnResult
from ._defaults import CANCEL_POLL_SEC
from .transport import LineReader, TurnCancelled
from .wire import APPROVAL_METHODS, approval_payload, encode, turn_frame_type, valid_lease


@dataclass
class _StartReport:
    dispatched: bool = False
    pending: str | None = None
    confirmed: list[str] = field(default_factory=list)
    binding: PoolBinding | None = None

    def interrupted(self, req, exit_code, reason, detail="", *, metrics=None):
        binding = self.binding
        return TurnResult(
            False, exit_code, binding.thread_id if binding else req.session_id, reason=reason, detail=detail,
            pool_instance_id=binding.pool_instance_id if binding else None,
            turn_id=binding.turn_id if binding else None,
            started_attempt_ids=tuple(self.confirmed), start_unknown=self.pending is not None, metrics=metrics or {},
            stop_unconfirmed=self.dispatched,
            can_retry_salvage=not self.dispatched and reason == "pool_unavailable" and self.pending is None and not self.confirmed,
        )


class _CancelUnconfirmed(Exception):
    def __init__(self, result: TurnResult) -> None:
        super().__init__(result.detail)
        self.result = result


class ClientSession:
    def __init__(self, conn, runner, cancel_timeout):
        self.conn = conn
        self.config_dir = runner.config_dir
        self.approval_handler = runner.approval_handler
        self.cancel_timeout = cancel_timeout
        self.send_lock = Lock()
        self.closing = False
        self.workers = []

    def send(self, frame, *, closing=False):
        with self.send_lock:
            if not self.closing:
                self.closing = closing
                self.conn.sendall(frame)

    def close(self):
        with self.send_lock:
            self.closing = True
        deadline = time.monotonic() + CANCEL_POLL_SEC
        for worker in self.workers:
            worker.join(max(0, deadline - time.monotonic()))

    def receive(self, stream, req, starts, policy):
        cancel_check = req.cancel_check
        while True:
            try:
                message = stream.read(cancel_check=cancel_check)
            except TurnCancelled:
                return self._cancel_turn(stream, req, starts, policy)
            kind = turn_frame_type(message)
            if kind == "started_attempt":
                attempt_id = message["started_attempt_id"]
                if not starts.pending or attempt_id != starts.pending:
                    raise ValueError("Invalid start confirmation")
                starts.confirmed.append(attempt_id)
                starts.pending = None
                if req.lease_id is not None:
                    raw = message["pool_binding"]
                    if (not isinstance(raw, dict) or not valid_lease(raw.get("lease_id"), raw.get("generation"))
                            or (raw["lease_id"], raw["generation"]) != (req.lease_id, req.generation)):
                        raise ValueError("Mismatched lease in start confirmation")
                    binding = PoolBinding(**raw)
                    if not all(isinstance(value, str) and value.strip() for value in (
                            binding.pool_instance_id, binding.thread_id, binding.turn_id)):
                        raise ValueError("Invalid pool binding")
                    starts.binding = binding
                    if req.on_pool_binding:
                        req.on_pool_binding(binding)
                if req.confirm_start:
                    req.confirm_start(attempt_id)
                continue
            if kind == "reserve_attempt":
                previous = message["reserve_attempt"]
                next_id = None
                if req.budget and req.reserve_attempt and isinstance(previous, str):
                    try:
                        next_id = req.reserve_attempt(previous)
                    except Exception:
                        # A failed durable reservation never authorizes another start.
                        next_id = None
                if isinstance(next_id, str):
                    starts.binding = None
                    starts.pending = next_id
                self.send(encode({
                    "frame_type": "reserve_attempt", "approval_id": message["approval_id"],
                    "result": {"attempt_id": next_id if isinstance(next_id, str) else None},
                }))
                continue
            if kind == "result":
                return message
            method, params = message["method"], message["params"]
            if method not in APPROVAL_METHODS or not isinstance(params, dict):
                raise ValueError("Invalid approval request from pool")
            # An approval callback can outlive the turn. Keep reading the connection for timeout or cancellation.
            if self.approval_handler is None:
                self._reply_approval(policy, message)
            else:
                worker = Thread(target=self._reply_approval, args=(policy, message), daemon=True)
                self.workers.append(worker)
                worker.start()

    def _reply_approval(self, policy: TurnSandboxPolicy, message: dict) -> None:
        try:
            self.send(self._approval(policy, message))
        except OSError:
            with suppress(OSError):
                self.conn.shutdown(socket.SHUT_RDWR)

    def _approval(self, policy: TurnSandboxPolicy, message: dict) -> bytes:
        method, params = message["method"], message["params"]
        response = {"frame_type": "approval", "approval_id": message["approval_id"]}
        rule = "guard:rpc.no_handler"
        if self.approval_handler is not None:
            try:
                req = RpcApprovalRequest(
                    method, params, policy.cwd, policy.repo, policy.sandbox == "readonly", str(self.config_dir),
                    role=policy.role, sandbox=policy.sandbox, turn_tmp=policy.turn_tmp or "",
                    graph_dir=policy.graph_dir or "", sandbox_policy=policy,
                )
                decision = self.approval_handler(req)
                return encode({**response, "result": approval_payload(method, params, decision),
                               "accepted": decision.accept is True, "rule": decision.rule})
            except Exception:
                rule = "guard:rpc.callback_error"
        return encode({**response, "result": approval_payload(method, params), "accepted": False, "rule": rule})

    def _cancel_turn(self, stream: LineReader, req: TurnRequest, starts: _StartReport,
                     policy: TurnSandboxPolicy) -> dict:
        deadline = time.monotonic() + self.cancel_timeout
        try:
            self.send(encode({"action": "cancel"}), closing=True)
            # Skip queued callbacks without granting approvals or reserving another attempt.
            while (remaining := deadline - time.monotonic()) > 0:
                reply = stream.read(remaining)
                if turn_frame_type(reply) == "result":
                    # A racing success is a complete answer, never a partial draft.
                    if reply["status"] == 0:
                        reply["final"] = ""
                        if "metrics" in reply:
                            reply["metrics"]["partial_output_bytes"] = 0
                    reply.update(status=130, reason="turn_cancelled")
                    return reply
            raise TimeoutError("Pool cancellation timed out")
        except (OSError, ValueError, TypeError, KeyError) as exc:
            retained = policy.turn_tmp and os.path.isdir(policy.turn_tmp)
            result = starts.interrupted(
                req, 130, "turn_cancelled", f"Stop unconfirmed: {exc}",
                metrics={"turn_tmp_retained": True} if retained else {},
            )
            raise _CancelUnconfirmed(result) from exc
