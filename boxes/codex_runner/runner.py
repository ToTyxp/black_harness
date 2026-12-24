"""Client entry points for turn execution, health, and pool lifecycle."""

from collections.abc import Callable
from contextlib import suppress
from dataclasses import asdict, dataclass, field
import fcntl
import math
import os
from pathlib import Path
import secrets
import socket
import stat
from threading import Thread
import time

from contracts.policies.guard_policy import get_guard_policy
from contracts.ports.guard_contract import RpcApprovalRequest, TurnSandboxPolicy, TurnSandboxRequest
from contracts.policies.model_policy import resolve_role_turn_policy
from contracts.primitives.json_strict import loads_strict
from contracts.ports.runner_contract import (
    ApprovalHandler, AttemptIdentity, CancelCheck, PoolBinding, PoolLiveSnapshot, ProbeSnapshot, SeatbeltDenyLookup,
    StopConfirmation, TurnRequest, TurnResult, TurnSandboxResolver,
    WORKER_RECEIPT_SCHEMA, parse_deliverables,
)
from contracts.primitives.runtime_env import (
    expand_host_path, resolve_cache_dir, resolve_codex_home, runtime_dirs, verify_current_snapshot,
)
from vocab.errors import BbxError
from vocab.protocol import TEMP_FAILURE_EXIT_CODE, TURN_TIMEOUT_EXIT_CODE

from ._defaults import (
    CANCEL_POLL_SEC, CONTROL_TIMEOUT, DETACH_TIMEOUT_SEC,
    DRAIN_TIMEOUT_SEC, POOL_LOCK_POLL_SEC, STARTUP_TIMEOUT,
)
from ._stops import read_stop
from .home import (
    ProxyCheck, checked_bin_paths, executable, native_config_digest, pool_denied_paths,
    private_directory, proxy_digest, proxy_preflight,
)
from .transport import (
    LAUNCH_LOCK, LOCK, PACKAGE_ROOT, LineReader, PoolTransport, TurnCancelled,
    UnixPoolTransport, check_cancelled, control, exchange,
)
from .wire import APPROVAL_METHODS, approval_payload, encode, turn_frame_type, valid_lease


_CANCEL_RECEIPT_TIMEOUT_SEC = DETACH_TIMEOUT_SEC + CONTROL_TIMEOUT


@dataclass
class _StartReport:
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
            can_retry_salvage=reason == "pool_unavailable" and self.pending is None and not self.confirmed,
        )


class _CancelUnconfirmed(Exception):
    def __init__(self, result: TurnResult) -> None:
        super().__init__(result.detail)
        self.result = result


def _valid_live_status(status: dict) -> bool:
    if not isinstance(status, dict) or status.get("running") is not True:
        return False
    live = status.get("live_turns")
    if (type(status.get("stopping")) is not bool
            or not isinstance(status.get("pool_instance_id"), str) or not status["pool_instance_id"].strip()
            or type(status.get("pid")) is not int or status["pid"] <= 0
            or not isinstance(status.get("snapshot_root"), str) or not status["snapshot_root"].strip()
            or not isinstance(live, list) or not all(isinstance(item, dict) for item in live)
            or type(status.get("active_turns")) is not int or status["active_turns"] != len(live)):
        return False
    for key in ("recent_tok_per_sec", "cache_hit_rate"):
        if key not in status:
            return False
        value = status[key]
        if value is None:
            continue
        if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
            return False
        if key == "cache_hit_rate" and value > 1:
            return False
    return True


def _processes_gone(pids: set[int]) -> bool:
    for pid in pids:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            continue
        except (OSError, OverflowError):
            return False
        return False
    return True


def _observe_pool(status: dict, pids: set[int]) -> None:
    if status.get("running") or status.get("stopping"):
        pid = status.get("pid")
        if type(pid) is not int or pid <= 0:
            raise ValueError("Invalid Codex pool pid")
        pids.add(pid)


def _poll_before(deadline: float) -> bool:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return False
    time.sleep(min(remaining, POOL_LOCK_POLL_SEC))
    return time.monotonic() < deadline


class CodexRunner:
    def __init__(
        self, approval_handler: ApprovalHandler | None = None,
        config_dir: Path | None = None, snapshot_root: str | None = None,
        proxy_check: ProxyCheck | None = None, transport: PoolTransport | None = None,
        seatbelt_denied_paths: SeatbeltDenyLookup | None = None,
        sandbox_resolver: TurnSandboxResolver | None = None, turn_tmp_root: Path | None = None,
    ) -> None:
        self.config_dir = expand_host_path(config_dir if config_dir is not None else runtime_dirs()[0]).absolute()
        self.snapshot_root = str(PACKAGE_ROOT if snapshot_root is None else snapshot_root)
        self.approval_handler = approval_handler
        self.proxy_check = proxy_check
        self.transport = UnixPoolTransport() if transport is None else transport
        self.seatbelt_denied_paths = seatbelt_denied_paths
        self.sandbox_resolver = sandbox_resolver
        self.turn_tmp_root = turn_tmp_root or resolve_cache_dir("bbx-turn-tmp")

    def read_pool_live_status(self) -> PoolLiveSnapshot:
        try:
            status = control(self.transport, self.config_dir, "status")
            if _valid_live_status(status):
                return PoolLiveSnapshot(
                    running=True, stopping=status["stopping"], pid=status["pid"], snapshot_root=status["snapshot_root"],
                    active_turns=status["active_turns"], live_turns=tuple(status["live_turns"]),
                    recent_tok_per_sec=status["recent_tok_per_sec"], cache_hit_rate=status["cache_hit_rate"],
                    pool_instance_id=status["pool_instance_id"],
                )
        except (OSError, ValueError, OverflowError, RecursionError):
            pass
        # A failed status request alone cannot distinguish an idle pool from a lost connection.
        try:
            fd = self._lock_pool(create=False)
        except FileNotFoundError:
            return PoolLiveSnapshot(running=False)
        except OSError:
            fd = None
        if fd is not None:
            os.close(fd)
            return PoolLiveSnapshot(running=False)
        return PoolLiveSnapshot(running=False, reachable=False, error="pool_unreachable")

    def confirm_turn_stopped(
        self, *, pool_instance_id: str, lease_id: str, generation: int,
        thread_id: str | None = None, turn_id: str | None = None,
    ) -> StopConfirmation:
        return self._turn_control("confirm_stopped", PoolBinding(
            pool_instance_id, thread_id, turn_id, lease_id, generation,
        ))

    def recorded_stop(
        self, request_id: str, attempt_id: str, lease_id: str, generation: int,
        pool: str | None, thread: str | None, turn: str | None,
    ) -> StopConfirmation:
        return read_stop(self.config_dir, request_id, attempt_id, PoolBinding(
            pool, thread, turn, lease_id, generation,
        ), self._pool_released)

    def _pool_released(self, pool_instance_id: str) -> bool:
        # A transport failure says nothing about the lifetime of the lock holder.
        fd = self._lock_pool(create=False)
        if fd is not None:
            os.close(fd)
            return True
        status = control(self.transport, self.config_dir, "status")
        current = status.get("pool_instance_id")
        return (status.get("running") is True and isinstance(current, str)
                and bool(current.strip()) and current != pool_instance_id)

    def interrupt_turn(
        self, *, pool_instance_id: str, lease_id: str, generation: int,
        thread_id: str | None = None, turn_id: str | None = None,
        request_id: str | None = None, attempt_id: str | None = None,
    ) -> StopConfirmation:
        binding = PoolBinding(pool_instance_id, thread_id, turn_id, lease_id, generation)
        if request_id is None and attempt_id is None:
            return self._turn_control("interrupt", binding)
        if not all(isinstance(value, str) and value.strip() for value in (request_id, attempt_id)):
            return StopConfirmation(False, "binding_unknown")
        return self._turn_control("interrupt", binding, request_id=request_id, attempt_id=attempt_id)

    def _turn_control(self, action: str, binding: PoolBinding, **identity: str) -> StopConfirmation:
        try:
            request = {"action": action, **asdict(binding), **identity}
            with exchange(self.transport, self.config_dir, request) as (_, stream):
                data = stream.read(CONTROL_TIMEOUT)
            if data.get("unstarted") is not None:
                data["unstarted"] = AttemptIdentity(**data["unstarted"])
            result = StopConfirmation(**data)
            if result.reason == "not_started" or result.unstarted is not None:
                if (action != "interrupt" or not identity or binding.thread_id is not None
                        or binding.turn_id is not None or result.pool_instance_id != binding.pool_instance_id
                        or not result.proves_unstarted(AttemptIdentity(**identity, lease_id=binding.lease_id,
                                                                      generation=binding.generation))):
                    return StopConfirmation(False, "binding_mismatch")
                return result
        except (OSError, ValueError, KeyError, TypeError):
            return StopConfirmation(False, "pool_unavailable")
        if type(result.confirmed) is not bool or (result.confirmed and (
            result.pool_instance_id != binding.pool_instance_id
            or not result.thread_id or not result.turn_id
            or binding.thread_id not in (None, result.thread_id)
            or binding.turn_id not in (None, result.turn_id)
        )):
            return StopConfirmation(False, "binding_mismatch")
        return result

    def probe(self) -> ProbeSnapshot:
        errors = []
        path = ""
        proxy_ok = False
        try:
            path = executable()
        except BbxError as exc:
            errors.append(str(exc))
        try:
            proxy_preflight(self.proxy_check)
            proxy_ok = True
        except BbxError as exc:
            errors.append(str(exc))
        return ProbeSnapshot(bool(path and proxy_ok), proxy_ok, path, self.read_pool_live_status(), ". ".join(errors))

    def drain_under_launch_lock(self, swap_fn: Callable[[], None], timeout_sec: float) -> None:
        deadline = time.monotonic() + max(timeout_sec, 0)
        self.config_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        while (gate := self._try_launch_gate()) is None:
            if not _poll_before(deadline):
                raise RuntimeError("Could not acquire Codex pool launch lock within timeout")
        try:
            if not self._drain_until(deadline) or time.monotonic() > deadline:
                raise RuntimeError("Codex pool failed to drain within timeout; aborting pointer switch")
            swap_fn()
        finally:
            os.close(gate)

    def drain_pool(self, timeout_sec: float = DRAIN_TIMEOUT_SEC) -> bool:
        return self._drain_until(time.monotonic() + max(timeout_sec, 0))

    def _drain_until(self, deadline: float) -> bool:
        observed = set()
        stopping = False
        while True:
            try:
                fd = self._lock_pool(create=False)
            except FileNotFoundError:
                return not observed
            except OSError:
                return False
            if fd is not None:
                try:
                    if _processes_gone(observed):
                        return True
                finally:
                    os.close(fd)
            elif (remaining := deadline - time.monotonic()) > 0:
                status = control(self.transport, self.config_dir, "status" if stopping else "stop", remaining)
                try:
                    _observe_pool(status, observed)
                except ValueError:
                    return False
                stopping = stopping or bool(status.get("stopping"))
            if not _poll_before(deadline):
                return False

    def run_turn(self, req: TurnRequest, *, request_id: str | None = None) -> TurnResult:
        starts = _StartReport()
        try:
            check_cancelled(req.cancel_check)
            try:
                turn = _request(req)
                turn["request_id"] = request_id
                proxy = proxy_preflight(self.proxy_check)
                codex = executable()
                checked_bin_paths(self.config_dir, codex)
                policy = self._resolve_sandbox(turn, codex)
                turn["sandbox_policy"] = policy.to_dict()
                host_paths = (
                    self.seatbelt_denied_paths(self.config_dir)
                    if self.seatbelt_denied_paths is not None else frozenset()
                )
                denied_paths = pool_denied_paths(self.config_dir, host_paths)
                identity = {
                    "codex": codex,
                    "snapshot_root": self.snapshot_root,
                    "proxy_digest": proxy_digest(proxy),
                    "config_digest": native_config_digest(self.config_dir, denied_paths),
                }
            except BbxError as exc:
                return TurnResult(False, exc.exit_code, req.session_id, phase=exc.phase, reason=exc.code, detail=str(exc))
            except (OSError, ValueError, TypeError, OverflowError) as exc:
                return TurnResult(False, 64, req.session_id, phase="preflight", reason="invalid_codex_request", detail=str(exc))

            try:
                self._ensure_pool(identity, proxy, req.cancel_check, denied_paths)
            except BbxError as exc:
                return TurnResult(False, exc.exit_code, req.session_id, phase=exc.phase, reason=exc.code, detail=str(exc))
            response = self._run(turn, identity, req, starts, policy)
            return _result(req, response)
        except _CancelUnconfirmed as exc:
            return exc.result
        except TurnCancelled:
            return starts.interrupted(req, 130, "turn_cancelled")
        except (OSError, ValueError, KeyError, TypeError) as exc:
            return starts.interrupted(req, TEMP_FAILURE_EXIT_CODE, "pool_unavailable", str(exc))

    def _lock_pool(self, *, create: bool) -> int | None:
        return self._try_lock(LOCK, create=create)

    def _try_launch_gate(self) -> int | None:
        return self._try_lock(LAUNCH_LOCK, create=True)

    def _try_lock(self, name: str, *, create: bool) -> int | None:
        flags = os.O_NOFOLLOW | os.O_NONBLOCK
        flags |= os.O_RDWR | os.O_CREAT if create else os.O_RDONLY
        fd = os.open(self.config_dir / name, flags, 0o600)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
                raise OSError(f"Invalid Codex pool lock: {name}")
            if name == LOCK and stat.S_IMODE(info.st_mode) != 0o600:
                raise OSError("Invalid Codex pool lock file permissions")
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return None
        except BaseException:
            os.close(fd)
            raise
        return fd

    def _resolve_sandbox(self, turn: dict, codex: str) -> TurnSandboxPolicy:
        if self.sandbox_resolver is None:
            raise ValueError("Missing Codex sandbox resolver")
        token = secrets.token_hex(16)
        temporary = None
        if get_guard_policy().sandboxes[turn["sandbox"]].private_tmp:
            temporary = str(expand_host_path(self.turn_tmp_root).resolve() / f"turn-{token}")
        request = TurnSandboxRequest(
            role=turn["role"], sandbox=turn["sandbox"], cwd=turn["cwd"], repo=turn["repo"],
            config_dir=str(self.config_dir), graph_dir=turn["graph_dir"], turn_tmp=temporary,
            codex_home=str(resolve_codex_home()), codex_bin=codex, profile_name=f"bbx_turn_{token}",
        )
        policy = self.sandbox_resolver(request)
        if not isinstance(policy, TurnSandboxPolicy) or any(
            getattr(policy, key) != getattr(request, key)
            for key in ("profile_name", "role", "sandbox", "cwd", "repo", "turn_tmp", "graph_dir")
        ):
            raise ValueError("Sandbox policy does not match this Codex turn")
        return policy

    def _ensure_pool(self, identity: dict, proxy: dict[str, str], cancel_check: CancelCheck | None,
                     denied: tuple[str, ...]) -> None:
        check_cancelled(cancel_check)
        deadline = time.monotonic() + STARTUP_TIMEOUT
        control_timeout = CANCEL_POLL_SEC if cancel_check is not None else CONTROL_TIMEOUT
        private_directory(self.config_dir)
        while (gate := self._try_launch_gate()) is None:
            if not _poll_before(deadline):
                raise TimeoutError("Codex pool launch lock is busy")
            check_cancelled(cancel_check)
        try:
            verify_current_snapshot(PACKAGE_ROOT)
            # Keep the gate through rotation so another launcher cannot miss the retiring PID.
            observed = set()
            while time.monotonic() < deadline:
                check_cancelled(cancel_check)
                status = control(self.transport, self.config_dir, "status",
                                 min(control_timeout, deadline - time.monotonic()))
                _observe_pool(status, observed)
                if status.get("running") and not status.get("stopping"):
                    if all(status.get(key) == value for key, value in identity.items()):
                        return
                    check_cancelled(cancel_check)
                    stopped = control(self.transport, self.config_dir, "stop",
                                      min(control_timeout, deadline - time.monotonic()))
                    _observe_pool(stopped, observed)
                if (lock := self._lock_pool(create=True)) is not None:
                    try:
                        check_cancelled(cancel_check)
                        if _processes_gone(observed) and time.monotonic() < deadline:
                            self.transport.launch(self.config_dir, lock, identity, proxy, deadline, denied,
                                                  cancel_check=cancel_check)
                            return
                    finally:
                        os.close(lock)
                _poll_before(deadline)
            raise TimeoutError("Codex pool is still starting or draining")
        finally:
            os.close(gate)

    def _run(self, turn: dict, identity: dict, req: TurnRequest, starts: _StartReport,
             policy: TurnSandboxPolicy) -> dict:
        cancel_check = req.cancel_check
        request = {"action": "run", "identity": identity, "turn": turn}
        with exchange(self.transport, self.config_dir, request, cancel_check=cancel_check) as (conn, stream):
            if req.budget:
                starts.pending = req.budget.attempt_id
            while True:
                try:
                    message = stream.read(cancel_check=cancel_check)
                except TurnCancelled:
                    return _cancel_turn(conn, stream, req, starts, policy)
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
                            pass
                    if isinstance(next_id, str):
                        starts.binding = None
                        starts.pending = next_id
                    conn.sendall(encode({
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
                    self._reply_approval(conn, policy, message)
                else:
                    Thread(target=self._reply_approval, args=(conn, policy, message), daemon=True).start()

    def _reply_approval(self, conn: socket.socket, policy: TurnSandboxPolicy, message: dict) -> None:
        try:
            conn.sendall(self._approval(policy, message))
        except OSError:
            with suppress(OSError):
                conn.shutdown(socket.SHUT_RDWR)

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


def _cancel_turn(conn: socket.socket, stream: LineReader, req: TurnRequest, starts: _StartReport,
                 policy: TurnSandboxPolicy) -> dict:
    deadline = time.monotonic() + _CANCEL_RECEIPT_TIMEOUT_SEC
    try:
        conn.sendall(encode({"action": "cancel"}))
        # Skip queued callbacks without granting approvals or reserving another attempt.
        while (remaining := deadline - time.monotonic()) > 0:
            reply = stream.read(remaining)
            if turn_frame_type(reply) == "result":
                # Completion may race cancellation. Preserve the pool's stop evidence in either case.
                reply.update(status=130, reason="turn_cancelled", final="")
                return reply
        raise TimeoutError("Pool cancellation timed out")
    except (OSError, ValueError, TypeError, KeyError) as exc:
        retained = policy.turn_tmp and os.path.isdir(policy.turn_tmp)
        result = starts.interrupted(
            req, 130, "turn_cancelled", f"Stop unconfirmed: {exc}",
            metrics={"turn_tmp_retained": True} if retained else {},
        )
        raise _CancelUnconfirmed(result) from exc


def _request(req: TurnRequest) -> dict:
    if req.sandbox not in get_guard_policy().rpc_roles.get(req.role, {}):
        raise ValueError("Unsupported Codex role and sandbox combination")
    if req.session_id is not None and (not isinstance(req.session_id, str) or not req.session_id):
        raise ValueError("Invalid Codex session ID")
    if (req.lease_id is not None or req.generation is not None) and not valid_lease(req.lease_id, req.generation):
        raise ValueError("Invalid lease ID or generation")
    model = req.model
    if req.budget and model is None:
        model = req.budget.frozen_model
    policy = resolve_role_turn_policy(
        req.role,
        model=model, effort=req.effort, service_tier=req.service_tier,
    )
    timeout = req.timeout_sec
    if (timeout is not None
            and (type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0)):
        raise ValueError("Codex turn timeout must be finite and greater than zero")
    if not isinstance(req.prompt, str) or (req.instructions is not None and not isinstance(req.instructions, str)):
        raise ValueError("Codex prompt and instructions must be text")
    cwd, repo = Path(req.cwd).resolve(strict=True), Path(req.repo).resolve(strict=True)
    if not cwd.is_dir() or not repo.is_dir():
        raise ValueError("Codex requires working and repository directories")
    return {
        "cwd": str(cwd), "repo": str(repo), "prompt": req.prompt, "sandbox": req.sandbox,
        "role": req.role, "graph_dir": str(Path(req.graph_dir).resolve(strict=True)) if req.graph_dir else None,
        "model": policy.model,
        "lease_id": req.lease_id, "generation": req.generation,
        "effort": policy.effort,
        "budget": asdict(req.budget) if req.budget is not None else None,
        "service_tier": policy.service_tier_preference[0] if req.service_tier is not None else None,
        "instructions": req.instructions, "session_id": req.session_id,
        "multi_agent": bool(req.multi_agent), "timeout_sec": timeout,
        "output_schema": dict(req.output_schema) if req.output_schema is not None else None,
    }


def _result(req: TurnRequest, response: dict) -> TurnResult:
    code = response["status"]
    if type(code) is not int:
        raise ValueError("Invalid pool turn status")
    raw = response.get("final", "")
    pool_exited = response.get("pool_exited") is True
    fields = {
        "session_id": response.get("session_id") or req.session_id,
        "started_attempt_ids": tuple(response.get("started_attempt_ids", ())),
        "pool_instance_id": response.get("pool_instance_id"), "turn_id": response.get("turn_id"),
        "pool_exited": pool_exited,
        "start_unknown": pool_exited or (req.budget is not None and response.get("start_unknown") is not False),
        "raw_text": raw, "metrics": response.get("metrics", {}),
    }
    if code or req.output_schema is None:
        can_retry_salvage = (
            code in (TEMP_FAILURE_EXIT_CODE, TURN_TIMEOUT_EXIT_CODE)
            and response.get("can_retry_salvage", code == TEMP_FAILURE_EXIT_CODE) is True
        )
        return TurnResult(code == 0, code, **fields, reason=response.get("reason", ""), detail=response.get("detail", ""),
                          can_retry_salvage=can_retry_salvage)
    deliverables = ()
    try:
        structured = loads_strict(raw)
        if req.output_schema == WORKER_RECEIPT_SCHEMA:
            if isinstance(structured, dict) and structured.keys() == {"state", "summary", "assumptions"}:
                return TurnResult(False, 70, **fields, phase="receipt", reason="DELIVERABLES_MISSING")
            if (not isinstance(structured, dict) or structured.keys() != WORKER_RECEIPT_SCHEMA["properties"].keys()
                    or structured["state"] not in WORKER_RECEIPT_SCHEMA["properties"]["state"]["enum"]
                    or not isinstance(structured["summary"], str) or not _strings(structured["assumptions"])):
                raise ValueError("Invalid worker receipt")
            deliverables = parse_deliverables(structured["deliverables"], allow_empty=structured["state"] != "completed")
    except ValueError:
        return TurnResult(False, 70, **fields, phase="receipt", reason="receipt_invalid" if raw else "receipt_missing")
    values = structured if isinstance(structured, dict) else {}
    state, summary, assumptions = (values.get(key) for key in ("state", "summary", "assumptions"))
    return TurnResult(True, 0, **fields, deliverables=deliverables, worker_state=state if isinstance(state, str) else None,
                      summary=summary if isinstance(summary, str) else "", assumptions=tuple(assumptions) if _strings(assumptions) else ())


def _strings(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)
