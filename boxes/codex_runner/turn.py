"""One routed app-server turn and its in-memory telemetry."""

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import asdict
import math
import os
from pathlib import Path
import time

from contracts.ports.guard_contract import RPC_FILE_CHANGE_APPROVAL, TurnSandboxPolicy
from contracts.policies.model_policy import (
    DEFAULT_SERVICE_TIER_PREFERENCE, IDLE_TIMEOUT_SEC, OVERTIME_IDLE_TIMEOUT_SEC,
    WORKER_REASONING_EFFORTS, resolve_turn_timeouts,
)
from contracts.ports.runner_contract import (
    MAX_CONSECUTIVE_APPROVAL_DENIALS, MAX_CONSECUTIVE_CMD_FAILURES, BudgetEnvelope, LiveTurnPublic, PoolBinding,
)
from contracts.primitives.json_strict import StrictJsonError, loads_strict
from contracts.primitives.text_budget import clip_utf8
from vocab import BbxError, parse_branch_ref, parse_run_id, parse_slice_id, short_branch_name
from vocab.protocol import TEMP_FAILURE_EXIT_CODE, TURN_TIMEOUT_EXIT_CODE

from ._defaults import APP_RPC_TIMEOUT_SEC
from ._settings import DEFAULT_NEUTRAL_WORKER_INSTRUCTIONS as DEFAULT_NEUTRAL_WORKER_INSTRUCTIONS
from ._settings import SandboxMismatch, _check_security, _thread_params
from ._detach import detach
from ._turn_usage import TurnUsage
from .app_server import TERMINAL, AppServer, RpcError, RpcRejected, TurnRoute, thread_id, turn_id
from .model_tiers import (
    normalize_service_tier as normalize_service_tier,
    resolve_service_tier_candidates as resolve_service_tier_candidates,
    should_fallback_service_tier as should_fallback_service_tier,
    was_service_tier_silently_dropped as was_service_tier_silently_dropped,
)
from .wire import APPROVAL_METHODS


_TAIL_BYTES = 16384
_MAX_PERIOD = 256
_MAX_IDENTICAL_SUCCESSES = 8


def _fingerprint(cwd: str) -> dict | None:
    """Sample top-level entries without following links or walking the tree."""
    try:
        sample = {}
        with os.scandir(cwd) as entries:
            for entry in entries:
                info = entry.stat(follow_symlinks=False)
                sample[entry.name] = (info.st_mtime_ns, info.st_size)
        return sample
    except OSError:
        return None


class BudgetRejected(ValueError):
    pass


def _envelope_ids(role: str, prompt: str) -> dict:
    """Only structured review and worker envelopes supply public identifiers."""
    if role not in ("review", "worker"):
        return {}
    try:
        envelope = loads_strict(prompt)
        if not isinstance(envelope, dict):
            return {}
        if role == "review":
            return {"branch": short_branch_name(parse_branch_ref(envelope.get("branch")))}
        ids = {"slice_id": parse_slice_id(envelope.get("slice_id"))}
        for key in ("instance_id", "run_id"):
            if key in envelope:
                with suppress(BbxError):
                    ids[key] = parse_run_id(envelope[key])
        return ids
    except (StrictJsonError, BbxError):
        return {}


class Turn:
    def __init__(
        self,
        rpc: AppServer,
        request: dict,
        approve,
        default_effort: str | None = None,
        *,
        persist_start=None, finish_attempt=None,
        pool_instance_id: str = "",
        tier_candidates: tuple[str, ...] = DEFAULT_SERVICE_TIER_PREFERENCE,
        model_key: str = "",
        reserve_attempt: Callable[[str], Awaitable[str | None]] | None = None,
        confirm_start: Callable[[str, PoolBinding | None], Awaitable[None]] | None = None,
        record_unsupported_tier: Callable[[str, str], None] | None = None,
    ) -> None:
        self.rpc = rpc
        self.request = request
        self.policy = TurnSandboxPolicy.from_dict(request["sandbox_policy"])
        if (any(getattr(self.policy, key) != request.get(key) for key in ("role", "sandbox", "cwd", "repo"))
                or self.policy.network_access or self.policy.env_set.get("TMPDIR") != self.policy.turn_tmp):
            raise ValueError("Inconsistent Codex sandbox policy")
        self.is_worker = self.policy.role == "worker"
        self.identifiers = _envelope_ids(self.policy.role, request["prompt"])
        self.pool_instance_id = pool_instance_id
        self.pool_exited = False
        self.detached = asyncio.Event()
        self.final_settled = asyncio.Event()
        self.file_changes = {}
        self.budget = BudgetEnvelope(**request["budget"]) if request.get("budget") is not None else None
        self.reserve_attempt = reserve_attempt
        self.confirm_start = confirm_start
        self.start_unknown = False
        self.attempt_id = self.budget.attempt_id if self.budget else None
        self.started_attempt_ids: list[str] = []
        self.previous_turns: set[tuple[str, str]] = set()
        self.approve = approve
        self.prepared = None
        self.persist_start = persist_start
        self.finish_attempt = finish_attempt
        self.tier_candidates = tuple(tier_candidates)
        self.model_key = model_key
        self.resolved_model: str | None = None
        self.record_unsupported_tier = record_unsupported_tier
        self.route = TurnRoute()
        self.sid = request["session_id"]
        self.turn_id = None
        self.start_call = None
        self.usage = TurnUsage(
            request.get("effort") or default_effort,
            self.route.children,
            requested_tier=self.tier_candidates[0] if self.tier_candidates else None,
            model=model_key or request.get("model") or None,
            sandbox=request.get("sandbox"),
            policy_id=self.policy.policy_id,
        )
        self.command_repeats = self.approval_denials = 0
        self.last_command = None
        self.last_liveness = self.usage.started
        self.progress = False
        self.idle_limit = None
        self.soft_deadline = None
        self.message_meta = {}
        self.tail = bytearray()
        self.completed_steps = set()
        self.deltas: list[tuple[str, str]] = []
        # None means the latest eligible message completion lost its body in projection.
        self.final: str | None = ""

    def _mark_tier_unsupported(self, tier: str | None) -> None:
        if tier is None or self.record_unsupported_tier is None:
            return
        self.record_unsupported_tier(self.model_key, tier)
        if self.resolved_model and self.resolved_model != self.model_key:
            self.record_unsupported_tier(self.resolved_model, tier)

    def _turn_start_params(self, service_tier: str | None) -> dict:
        params = {
            "threadId": self.sid,
            "input": [{"type": "text", "text": self.request["prompt"]}],
        }
        if self.request.get("effort"):
            params["effort"] = self.request["effort"]
        if service_tier:
            params["serviceTier"] = service_tier
        if self.request["output_schema"] is not None:
            params["outputSchema"] = self.request["output_schema"]
        return params

    def _check_effort(self, effort: str | None) -> None:
        levels = WORKER_REASONING_EFFORTS
        if self.budget and (effort not in levels or self.budget.max_effort not in levels
                            or levels.index(effort) > levels.index(self.budget.max_effort)):
            raise BudgetRejected("Reasoning effort outside frozen budget")

    def _check_budget(self, params: dict) -> None:
        budget = self.budget
        if budget is None:
            return
        if any(type(limit) is not int or limit < 1 for limit in (budget.max_parallel, budget.max_attempts)):
            raise BudgetRejected("Invalid budget limits")
        if not isinstance(self.attempt_id, str) or not self.attempt_id.strip():
            raise BudgetRejected("Missing attempt reservation")
        if len(self.started_attempt_ids) >= budget.max_attempts:
            raise BudgetRejected("Attempt limit reached")
        deadline = budget.deadline_ts
        if deadline is not None and (type(deadline) not in (int, float) or not math.isfinite(deadline)
                                     or time.time() >= deadline):
            raise BudgetRejected("Invalid or expired budget deadline")
        if budget.frozen_model is not None:
            if (not isinstance(budget.frozen_model, str) or not budget.frozen_model.strip()
                    or (self.request.get("model") or self.model_key or self.resolved_model) != budget.frozen_model
                    or self.resolved_model != budget.frozen_model):
                raise BudgetRejected("Requested or resolved model differs from frozen model")
            params["model"] = budget.frozen_model
        effort = params.get("effort") or self.usage.effort
        self._check_effort(effort)
        params["effort"] = effort

    async def _start_and_run_turn(self, service_tier: str | None) -> dict:
        params = self._turn_start_params(service_tier)
        self._check_budget(params)
        if self.budget and self.attempt_id in self.started_attempt_ids:
            if self.reserve_attempt is None:
                raise BudgetRejected("No attempt allocator")
            granted = await self.reserve_attempt(self.attempt_id)
            if not granted:
                raise BudgetRejected("No attempt reservation")
            self.attempt_id = granted
            if self.attempt_id in self.started_attempt_ids:
                raise BudgetRejected("Attempt reservation reused")
            self._check_budget(params)
        if self._expired():
            raise TimeoutError
        self.usage.requested_tier = service_tier
        self.previous_turns = self.route.active | self.route.completed
        self.turn_id = None
        if self.persist_start:
            self.persist_start(self)
        # A late start reply can still identify a turn that detach needs to interrupt.
        self.usage.start_attempt()
        self.start_call = asyncio.create_task(self.rpc.call("turn/start", params, timeout=None))
        self.start_unknown = self.budget is not None
        try:
            response = await asyncio.wait_for(asyncio.shield(self.start_call), APP_RPC_TIMEOUT_SEC)
        except TimeoutError:
            self.start_unknown = True
            raise
        except RpcRejected:
            self.start_unknown = False
            raise
        tid = turn_id(response)
        if tid is None:
            raise RpcError("Codex app-server returned an invalid turn ID")
        self._register_start(tid)
        if self.budget and self.confirm_start:
            binding = self.binding() if self.request.get("lease_id") else None
            await self.confirm_start(self.attempt_id, binding)
        self._check_settings(response)
        if isinstance(response.get("turn"), dict):
            self._check_settings(response["turn"])
        return await self.events(self.hard_deadline)

    def _observed_ids(self) -> set[str]:
        observed = (self.route.active | self.route.completed) - self.previous_turns
        return {tid for sid, tid in observed if sid == self.sid}

    def _register_start(self, tid: str) -> None:
        # A failed promotion still consumes the attempt. Only publish a durable ID.
        if self.budget:
            self.started_attempt_ids.append(self.attempt_id)
        self.start_unknown = False
        if self.persist_start:
            self.persist_start(self, tid)
        self.turn_id = tid

    def binding(self) -> PoolBinding:
        return PoolBinding(self.pool_instance_id, self.sid, self.turn_id,
                           self.request["lease_id"], self.request["generation"])

    def snapshot(self, *, public: bool = False) -> dict:
        row = {
            "role": self.policy.role, "is_worker": self.is_worker,
            "repo": self.policy.repo, "repo_name": Path(self.policy.repo).name,
            "branch": None, "slice_id": None, **self.identifiers,
            "lease_id": self.request.get("lease_id"), "generation": self.request.get("generation"),
        }
        usage = {"session_id": self.sid, "turn_id": self.turn_id, **self.usage.snapshot()}
        if public:
            metrics = LiveTurnPublic.from_mapping(usage)
            return {**row, "sandbox": self.policy.sandbox, **(asdict(metrics) if metrics else {})}
        return {**row, "pool_instance_id": self.pool_instance_id, **usage}

    def result(self, status: int, reason: str = "", detail: str = "") -> dict:
        final = self.final or ""
        metrics = self.usage.snapshot(final=True)
        if status and not final:
            final = "".join(text for key, text in self.deltas if self._eligible(key))
        # Detach and receipt validation can still turn completion into failure.
        metrics["idle_for_sec"] = max(0.0, time.monotonic() - self.last_liveness)
        metrics["partial_output_bytes"] = len(final.encode())
        return {
            "status": status, "reason": reason, "detail": detail, "session_id": self.sid,
            "pool_instance_id": self.pool_instance_id, "turn_id": self.turn_id, "pool_exited": self.pool_exited,
            "started_attempt_ids": self.started_attempt_ids,
            "start_unknown": self.start_unknown,
            "final": final, "metrics": metrics,
        }

    def _heartbeat(self, *, progress: bool = True) -> None:
        self.progress |= progress
        self.last_liveness = time.monotonic()
        if self.idle_limit is not None:
            self._arm_timeout()

    def _arm_timeout(self) -> None:
        self.deadline = min(self.hard_deadline, self.last_liveness + self.idle_limit)
        self.timer.reschedule(asyncio.get_running_loop().time() + self.deadline - time.monotonic())

    def _expired(self) -> bool:
        # A busy queue can drain synchronously without yielding to scheduled timers.
        if self.soft_deadline is not None and time.monotonic() >= self.soft_deadline:
            self._soft_boundary()
        return time.monotonic() >= self.deadline

    def _soft_boundary(self) -> None:
        if self.soft_deadline is None or self.timer.expired() or time.monotonic() >= self.deadline:
            return
        self.soft_deadline = None
        if not self.progress and self.baseline is not None:
            current = _fingerprint(self.policy.cwd)
            if current is not None and current != self.baseline:
                self._heartbeat()
        self.baseline = None
        if self.progress:
            self.idle_limit = OVERTIME_IDLE_TIMEOUT_SEC
            self._arm_timeout()
        else:
            self.deadline = time.monotonic()
            self.timer.reschedule(asyncio.get_running_loop().time())

    async def run(self) -> dict:
        self.last_liveness = self.usage.started = time.monotonic()
        timeout_sec = self.request.get("timeout_sec")
        if self.sid and self.rpc.routes.setdefault(self.sid, self.route) is not self.route:
            return self.result(74, "session_busy")
        boundary = None
        try:
            if timeout_sec is None:
                limits = resolve_turn_timeouts(self.policy.role, self.request.get("effort"))
                timeout_sec = limits.max_sec
                self.idle_limit = IDLE_TIMEOUT_SEC
            self.deadline = self.hard_deadline = self.usage.started + timeout_sec
            async with asyncio.timeout(self.deadline - time.monotonic()) as self.timer:
                if self.idle_limit is not None:
                    self._arm_timeout()
                    self.soft_deadline = self.usage.started + limits.soft_sec
                    self.baseline = _fingerprint(self.policy.cwd) if self.policy.sandbox != "readonly" else None
                    boundary = asyncio.get_running_loop().call_later(
                        self.soft_deadline - time.monotonic(), self._soft_boundary,
                    )
                try:
                    return await self._run_with_tiers()
                finally:
                    self.file_changes.clear()
                    if boundary:
                        boundary.cancel()
        except BudgetRejected as exc:
            return self.result(64, "budget_rejected", str(exc))
        except SandboxMismatch as exc:
            return self.result(64, "sandbox_mismatch", str(exc))
        except TimeoutError:
            return self.result(TURN_TIMEOUT_EXIT_CODE, "turn_timeout")
        except OSError as exc:
            return self.result(TEMP_FAILURE_EXIT_CODE, "app_server_error", str(exc))
        except (KeyError, TypeError, ValueError) as exc:
            return self.result(TEMP_FAILURE_EXIT_CODE, "app_server_protocol_error", str(exc))

    async def _run_with_tiers(self) -> dict:
        candidates = self.tier_candidates
        thread_open = False
        while True:
            tier = candidates[0] if candidates else None
            remaining = candidates[1:]
            dropped = False
            try:
                if not thread_open:
                    self.usage.requested_tier = tier
                    response = await self.open_thread(_thread_params(self.request, self.policy, tier))
                    thread_open = True
                    dropped = was_service_tier_silently_dropped(response, tier, remaining)
                if not dropped:
                    outcome = await self._start_and_run_turn(tier)
                    if not (
                        outcome["status"] != 0
                        and outcome["reason"] == "turn_failed"
                        and not self.usage.steps
                        and not self.final
                        and should_fallback_service_tier(outcome["detail"], tier, remaining)
                    ):
                        return outcome
                    self.final = ""
                    self.deltas.clear()
                    self.message_meta.clear()
                    self.tail.clear()
            except RpcRejected as exc:
                if self.route.active:
                    raise
                if not should_fallback_service_tier(str(exc), tier, remaining):
                    raise
            if self.route.active or self.route.children:
                raise RpcError("Cannot retry with unsettled child activity")
            if self.finish_attempt and (observed := self._observed_ids()):
                if not self.turn_id:
                    tid, = observed
                    self._register_start(tid)
                self.finish_attempt(self)
            self.file_changes.clear()
            self._mark_tier_unsupported(tier)
            self.usage.resolved_tier = None
            candidates = remaining

    def _check_settings(self, settings: dict, *, opening: bool = False) -> None:
        _check_security(settings, self.policy, opening=opening)
        if not self.budget:
            return
        expected = self.budget.frozen_model or self.request.get("model") or self.resolved_model
        if "model" in settings and expected:
            model = settings["model"]
            if not isinstance(model, str) or model.strip() != expected:
                raise BudgetRejected("Server model drift")
        for key in ("reasoningEffort", "effort"):
            effort = settings.get(key)
            if effort is not None:
                self._check_effort(effort)

    def _apply_thread_settings(self, settings: dict, *, opening: bool = False) -> None:
        self._check_settings(settings, opening=opening)
        if isinstance(model := settings.get("model"), str) and model.strip():
            self.resolved_model = model.strip()
            self.usage.model = self.resolved_model
        if (resolved := normalize_service_tier(settings.get("serviceTier"))) is not None:
            self.usage.resolved_tier = resolved

    async def open_thread(self, params: dict) -> dict:
        method = "thread/start"
        if self.sid:
            method = "thread/resume"
            params.update(threadId=self.sid, excludeTurns=True)
        response = await self.rpc.call(method, params, timeout=APP_RPC_TIMEOUT_SEC)
        thread = response["thread"]
        sid = thread["id"]
        if not isinstance(sid, str) or not sid or (self.sid and self.sid != sid):
            raise RpcError("Codex returned an unexpected session ID")
        if self.rpc.routes.setdefault(sid, self.route) is not self.route:
            raise RpcError("Codex returned a session that is already running")
        self.sid = sid
        if "cwd" not in thread and "cwd" not in response:
            raise SandboxMismatch("Codex did not confirm the working directory")
        self._apply_thread_settings(response, opening=True)
        self._check_settings(thread)
        return response

    async def events(self, deadline: float | None = None) -> dict:
        # Expose the fixed ceiling to wrappers. The run timer tracks the moving idle deadline.
        while (message := await self.route.queue.get()) is not None:
            if self._expired():
                self.route.queue.put_nowait(message)
                raise TimeoutError
            method, params = message["method"], message["params"]
            sid = thread_id(params)
            matches = sid == self.sid and params.get("turnId") in (None, self.turn_id)
            routed = matches or sid != self.sid
            if "id" in message or (message.get("_oversized") and method in APPROVAL_METHODS):
                if await self._handle_request(message, routed):
                    return self.result(1, "turn_loop_breaker")
            elif routed or method == "turn/completed":
                if outcome := self._notification(sid, method, params, matches, message.get("_oversized")):
                    return outcome
        raise RpcError("Codex app-server closed its stream")

    async def _handle_request(self, message: dict, routed: bool) -> bool:
        if message.get("_oversized") and message["method"] in APPROVAL_METHODS:
            # The reader already declined the request before queueing it.
            return self._deny("guard:rpc.oversized_request")
        if routed and message["method"] in APPROVAL_METHODS:
            return await self.handle_approval(message, message["params"])
        self.rpc.respond(message)
        return False

    def _notification(self, sid, method, params, matches, oversized) -> dict | None:
        if method.startswith("item/"):
            if self._item_event(sid, method, params, matches, oversized):
                return self.result(1, "turn_loop_breaker")
        elif method == "thread/tokenUsage/updated":
            if isinstance(usage := params.get("tokenUsage"), dict):
                self.usage.update(sid, usage)
        elif method == "thread/settings/updated":
            settings = params.get("threadSettings", params)
            if not isinstance(settings, dict):
                raise SandboxMismatch("Invalid Codex thread settings")
            if matches:
                self._apply_thread_settings(settings)
            else:
                self._check_settings(settings)
        elif matches and method == "turn/started" and isinstance(params.get("turn"), dict):
            self._check_settings(params["turn"])
        elif method == "turn/completed":
            if tid := turn_id(params):
                for key in tuple(self.file_changes):
                    if key[:2] == (sid, tid):
                        del self.file_changes[key]
            if matches:
                return self._completion(params.get("turn"), oversized=oversized)
        return None

    def _item_event(self, sid, method, params, matches, oversized) -> bool:
        if method in ("item/started", "item/completed", "item/fileChange/patchUpdated"):
            self._snapshot_changes(sid, method, params, oversized)
        item = params.get("item")
        if (oversized and method in ("item/started", "item/completed")
                and isinstance(item, dict) and item.get("type") == "commandExecution"):
            self.last_command = None
            self.command_repeats = 0
        if params.get("delivery") == "async":
            return False
        if matches and method == "item/agentMessage/delta":
            key = params.get("itemId")
            if not isinstance(key, str) or self.message_meta.get(key, (None, None))[1] == "async":
                return False
            if oversized:
                self._remember_message({"id": key}, incomplete=True)
                return False
        if matches and not oversized:
            self.usage.record_stream(method, params)
        if matches and method == "item/agentMessage/delta":
            return self._record_delta(params)
        if method in ("item/started", "item/completed"):
            return self._record_item(sid, params, method == "item/completed", matches, oversized=oversized)
        return False

    def _record_delta(self, params: dict) -> bool:
        item_id, delta = params.get("itemId"), params.get("delta")
        if not (isinstance(item_id, str) and isinstance(delta, str) and delta and self._eligible(item_id)):
            return False
        self.deltas.append((item_id, delta))
        self.tail.extend(delta.encode())
        if len(self.tail) >= _TAIL_BYTES:
            del self.tail[:-_TAIL_BYTES]
            # A shift matching the first n-256 bytes is a candidate period.
            period = self.tail.find(self.tail[:-_MAX_PERIOD], 1)
            if period > 0 and self.tail[period:] == self.tail[:-period]:
                return True
        self._heartbeat()
        return False

    def _completion(self, completed, *, oversized=False) -> dict | None:
        if (isinstance(completed, dict) and completed.get("id") == self.turn_id
                and completed.get("status") != "inProgress"):
            if completed.get("status") not in TERMINAL:
                raise RpcError("Unknown turn completion status")
            self._check_settings(completed)
            return self.complete(completed, oversized=oversized)
        return None

    def _record_item(self, sid: str, params: dict, completed: bool, matches: bool, *, oversized=False) -> bool:
        item = params.get("item")
        if not isinstance(item, dict):
            return False
        if matches and not completed and item.get("type") == "agentMessage":
            self._remember_message(item)
        steps = len(self.usage.steps)
        self.usage.record_step(sid, params, item)
        item_id = item.get("id")
        advanced = len(self.usage.steps) > steps
        if completed and isinstance(item_id, str) and (sid, item_id) in self.usage.steps:
            if (sid, item_id) in self.completed_steps:
                return False
            self.completed_steps.add((sid, item_id))
            advanced = True
        if advanced and item.get("status") != "declined":
            self._heartbeat()
        if not completed:
            return False
        if matches:
            self.record_message(item, oversized=oversized)
        return self.command_repeated(sid, item)

    def _snapshot_changes(self, sid, method, params, oversized):
        item = params.get("item")
        patch = method == "item/fileChange/patchUpdated"
        source = params if patch else item
        item_id = source.get("itemId" if patch else "id") if isinstance(source, dict) else None
        key = sid, params.get("turnId"), item_id
        if not all(isinstance(value, str) and value.strip() for value in key):
            self.file_changes.clear()
            return
        self.file_changes.pop(key, None)
        if (oversized or method == "item/completed" or params.get("delivery") == "async"
                or not patch and item.get("type") != "fileChange"):
            return
        changes = source.get("changes")
        if not isinstance(changes, list) or not changes:
            return
        paths = []
        for change in changes:
            if not isinstance(change, dict) or not isinstance(path := change.get("path"), str) or not path.strip():
                return
            kind = change.get("kind")
            if (change.keys() - {"path", "kind", "diff"} or not isinstance(kind, dict)
                    or kind.get("type") not in ("add", "delete", "update")
                    or kind.keys() - {"type", "move_path"} or not isinstance(change.get("diff"), str)):
                return
            move = kind.get("move_path")
            if move is not None and (not isinstance(move, str) or not move.strip() or kind["type"] != "update"):
                return
            paths.append({"path": path, "kind": kind})
        self.file_changes[key] = paths

    def _deny(self, rule):
        self.usage.record_denial(rule)
        self.approval_denials += 1
        return self.approval_denials >= MAX_CONSECUTIVE_APPROVAL_DENIALS

    async def handle_approval(self, message: dict, params: dict) -> bool:
        if message["method"] == RPC_FILE_CHANGE_APPROVAL and not params.keys() & {"changes", "fileChanges"}:
            key = thread_id(params), params.get("turnId"), params.get("itemId")
            if all(isinstance(value, str) for value in key) and (changes := self.file_changes.get(key)):
                params = {**params, "changes": changes}
        approval = asyncio.create_task(self.approve(message["method"], params))
        try:
            await asyncio.wait((approval, self.rpc.reader), return_when=asyncio.FIRST_COMPLETED)
            if self.rpc.reader.done():
                raise RpcError("Codex app-server closed its stream")
            if self._expired():
                raise TimeoutError
            payload, accepted, rule = approval.result()
        except (asyncio.CancelledError, TimeoutError):
            with suppress(OSError, ValueError):
                self.rpc.respond(message)
            raise
        finally:
            if not approval.done():
                approval.cancel()
            await asyncio.gather(approval, return_exceptions=True)
        self.rpc.respond(message, payload)
        await self.rpc.drain()
        if accepted:
            self._heartbeat(progress=False)
            self.usage.approval_green += 1
            self.approval_denials = 0
            return False
        return self._deny(rule)

    def command_repeated(self, sid: str, item: dict) -> bool:
        if item.get("type") != "commandExecution":
            return False
        exit_code = item.get("exitCode")
        failed = item.get("status") == "failed" or (type(exit_code) is int and exit_code != 0)
        command = item.get("command")
        output = item.get("aggregatedOutput")
        success = type(exit_code) is int and exit_code == 0 and isinstance(output, str) and bool(output)
        signature = None
        if isinstance(command, str) and command and (failed or success):
            signature = (sid, item.get("cwd"), command, None if failed else output)
        self.command_repeats = self.command_repeats + 1 if signature and signature == self.last_command else 1
        self.last_command = signature
        return self.command_repeats >= (MAX_CONSECUTIVE_CMD_FAILURES if failed else _MAX_IDENTICAL_SUCCESSES)

    def _remember_message(self, item: dict, *, incomplete=False) -> None:
        key = item.get("id")
        if isinstance(key, str):
            phase, delivery, gap = self.message_meta.get(key, (None, None, False))
            self.message_meta[key] = (item.get("phase") or phase, item.get("delivery") or delivery, gap or incomplete)

    def _eligible(self, key: str) -> bool:
        phase, delivery, _ = self.message_meta.get(key, (None, None, False))
        return phase != "commentary" and delivery != "async"

    def record_message(self, item, *, oversized=False) -> None:
        if not isinstance(item, dict) or item.get("type") != "agentMessage":
            return
        text, item_id = item.get("text"), item.get("id")
        if isinstance(item_id, str):
            self._remember_message(item, incomplete=oversized)
            if not self._eligible(item_id):
                return
            if not isinstance(text, str) or not text:
                if self.message_meta[item_id][2]:
                    self.final = None
                    return
                text = "".join(delta for key, delta in self.deltas if key == item_id)
        elif item.get("phase") == "commentary" or item.get("delivery") == "async":
            return
        elif oversized:
            self.final = None
            return
        if isinstance(text, str) and text:
            self.final = text

    def complete(self, turn: dict, *, oversized=False) -> dict:
        items = turn.get("items")
        if isinstance(items, list):
            for item in items:
                self.record_message(item)
        if turn.get("status") in ("interrupted", "turn_aborted"):
            return self.result(130, "turn_interrupted")
        if turn.get("status") != "completed":
            return self.result(1, "turn_failed", clip_utf8(str(turn.get("error") or turn.get("status")), 500))
        if self.final is None or (oversized and not self.final):
            return self.result(1, "app_server_protocol_error",
                               "Oversized app-server frame prevented confirmation of the complete final answer")
        return self.result(0)

    async def detach(self) -> None:
        await detach(self)
