"""One routed app-server turn and its in-memory telemetry."""

import asyncio
from collections.abc import Callable, Mapping
from contextlib import suppress
from pathlib import Path
import time

from contracts.runner_contract import (
    DEFAULT_SERVICE_TIER_PREFERENCE, DEFAULT_TURN_TIMEOUT_SEC, MAX_CONSECUTIVE_APPROVAL_DENIALS,
    MAX_CONSECUTIVE_CMD_FAILURES, VALID_TOOL_KINDS,
)

from .app_server import AppServer, RpcError, RpcRejected, TurnRoute, thread_id, turn_id
from .wire import APPROVAL_METHODS


DEFAULT_NEUTRAL_WORKER_INSTRUCTIONS = "Follow the task instructions and report the outcome accurately."
DETACH_TIMEOUT_SEC = 3.0
NON_TOOL_ITEMS = {"agentMessage", "userMessage", "reasoning", "plan", "enteredReviewMode", "exitedReviewMode"}
_TIER_FAILURE_HINTS = (
    "unsupported", "invalid", "unavailable", "not available", "not supported", "unknown",
    "denied", "disallowed", "disabled", "not enabled", "not allowed", "does not support",
)


def normalize_service_tier(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip().lower()
    if not cleaned:
        return None
    return {
        "priority": "fast",
        "fast": "fast",
        "ultrafast": "ultrafast",
        "flex": "flex",
        "default": "default",
        "standard": "default",
    }.get(cleaned, "unknown")


def resolve_service_tier_candidates(
    explicit_tier: str | None,
    model: str | None,
    model_tiers: Mapping[str, frozenset[str]],
    unsupported_tiers: Mapping[str, set[str]],
    preference: tuple[str, ...] = DEFAULT_SERVICE_TIER_PREFERENCE,
) -> tuple[str, ...]:
    """Resolve ordered serviceTier candidates, preferring ultrafast and degrading to fast."""
    if explicit_tier:
        return (explicit_tier,)
    candidates = list(preference)
    if model and (supported := model_tiers.get(model)):
        effective = set(supported)
        if "priority" in effective:
            effective.add("fast")
        candidates = [tier for tier in candidates if tier in effective]
        if not candidates:
            return ()
    blocked = unsupported_tiers.get(model or "", set())
    return tuple(tier for tier in candidates if tier not in blocked)


def should_fallback_service_tier(detail: str, current_tier: str | None, remaining_tiers: tuple[str, ...]) -> bool:
    """Return whether a failed ultrafast request should deterministically fall back to the next tier."""
    if current_tier != "ultrafast" or not remaining_tiers:
        return False
    lowered = detail.lower()
    if any(token in lowered for token in ("ultrafast", "service_tier", "servicetier", "service tier")):
        return True
    return "tier" in lowered and any(hint in lowered for hint in _TIER_FAILURE_HINTS)


def was_service_tier_silently_dropped(
    response: Mapping[str, object],
    requested_tier: str | None,
    remaining_tiers: tuple[str, ...],
) -> bool:
    """Return whether thread/start or thread/resume silently dropped ultrafast to standard/null."""
    if requested_tier != "ultrafast" or not remaining_tiers or "serviceTier" not in response:
        return False
    return normalize_service_tier(response.get("serviceTier")) in (None, "default")


def _usage_counts(values: dict) -> tuple[int, int, int]:
    return tuple(
        value if type(value := values.get(key)) is int and value >= 0 else 0
        for key in ("inputTokens", "cachedInputTokens", "outputTokens")
    )


class TurnUsage:
    def __init__(
        self,
        effort: str | None,
        children: set[str],
        requested_tier: str | None = None,
        *,
        model: str | None = None,
        sandbox: str | None = None,
    ) -> None:
        self.input_tokens = self.cached_input_tokens = self.output_tokens = 0
        self.started = time.monotonic()
        self.last_updated = 0.0
        self.totals = {}
        self.effort = effort
        self.model = model or None
        self.sandbox = sandbox or None
        self.requested_tier = requested_tier
        self.resolved_tier: str | None = None
        self.children = children
        self.last_tool_kind = "none"
        self.steps = set()
        self.compactions = {}
        self.compaction_notices = {}
        self.approval_green = self.approval_red = 0

    def update(self, sid: str, usage: dict) -> None:
        last, total = usage.get("last"), usage.get("total")
        if not isinstance(total, dict) and not isinstance(last, dict):
            return
        if isinstance(total, dict):
            counts = _usage_counts(total)
            previous = self.totals.get(sid, (0, 0, 0))
            if sid in self.totals and counts == previous:
                return
            self.totals[sid] = counts
        if isinstance(last, dict):
            input_tokens, cached, output = _usage_counts(last)
        else:
            input_tokens, cached, output = (max(current - old, 0) for current, old in zip(counts, previous))
        self.input_tokens += input_tokens
        self.cached_input_tokens += cached
        self.output_tokens += output
        self.last_updated = time.monotonic()

    def record_step(self, sid: str, params: dict, item: dict) -> None:
        kind, item_id = item.get("type"), item.get("id")
        if not isinstance(kind, str) or not isinstance(item_id, str) or kind in NON_TOOL_ITEMS:
            return
        pair = (sid, item_id)
        if pair in self.steps:
            return
        self.steps.add(pair)
        if kind == "contextCompaction":
            thread_turn = (sid, turn_id(params))
            self.compactions[thread_turn] = self.compactions.get(thread_turn, 0) + 1
        else:
            self.last_tool_kind = kind if kind in VALID_TOOL_KINDS else "other"

    def snapshot(self) -> dict:
        elapsed = max(time.monotonic() - self.started, 0.0)
        data = {
            "input_tokens": self.input_tokens,
            "cached_input_tokens": self.cached_input_tokens,
            "output_tokens": self.output_tokens,
            "tok_per_sec": (
                round(self.output_tokens / max(elapsed, 0.001), 3)
                if self.last_updated else None
            ),
            "cache_hit_rate": (
                self.cached_input_tokens / self.input_tokens if self.input_tokens else None
            ),
            "step_count": len(self.steps),
            "elapsed_sec": elapsed,
            "last_tool_kind": self.last_tool_kind,
            "subagent_spawns": len(self.children),
            # The legacy notice and the item can describe the same compaction.
            "compaction_count": sum(
                max(self.compactions.get(key, 0), self.compaction_notices.get(key, 0))
                for key in self.compactions.keys() | self.compaction_notices.keys()
            ),
            "approval_green": self.approval_green,
            "approval_red": self.approval_red,
            "effort": self.effort,
        }
        if self.model:
            data["model"] = self.model
        if self.sandbox:
            data["sandbox"] = self.sandbox
        if self.requested_tier is not None:
            data["requested_tier"] = self.requested_tier
        if self.resolved_tier is not None:
            data["resolved_tier"] = self.resolved_tier
        return data


def _thread_params(request: dict, service_tier: str | None = None) -> dict:
    config = {"features": {"multi_agent": request["sandbox"] != "worktree" and bool(request.get("multi_agent", False))}}
    if request.get("effort"):
        config["model_reasoning_effort"] = request["effort"]
    readonly = request["sandbox"] == "readonly"
    params = {
        "cwd": request["cwd"],
        "approvalPolicy": "on-request",
        "developerInstructions": request["instructions"] or DEFAULT_NEUTRAL_WORKER_INSTRUCTIONS,
    }
    if readonly:
        config["project_doc_max_bytes"] = 0
        params["permissions"] = "bbx_readonly"
    else:
        params["sandbox"] = "danger-full-access"
    if request.get("model"):
        params["model"] = request["model"]
    if service_tier:
        params["serviceTier"] = service_tier
    params["config"] = config
    return params


class Turn:
    def __init__(
        self,
        rpc: AppServer,
        request: dict,
        approve,
        stop_pool,
        default_effort: str | None = None,
        *,
        tier_candidates: tuple[str, ...] = DEFAULT_SERVICE_TIER_PREFERENCE,
        model_key: str = "",
        record_unsupported_tier: Callable[[str, str], None] | None = None,
    ) -> None:
        self.rpc = rpc
        self.request = request
        self.approve = approve
        self.stop_pool = stop_pool
        self.tier_candidates = tuple(tier_candidates)
        self.model_key = model_key
        self.resolved_model: str | None = None
        self.record_unsupported_tier = record_unsupported_tier
        self.route = TurnRoute()
        self.sid = request["session_id"]
        self.turn_id = None
        self.start_call = None
        initial_tier = self.tier_candidates[0] if self.tier_candidates else None
        self.usage = TurnUsage(
            request.get("effort") or default_effort,
            self.route.children,
            requested_tier=initial_tier,
            model=model_key or request.get("model") or None,
            sandbox=request.get("sandbox"),
        )
        self.command_failures = self.approval_denials = 0
        self.last_failed_command = None
        self.completed_commands = set()
        self.deltas = {}
        self.final = ""

    def _mark_tier_unsupported(self, tier: str) -> None:
        if self.record_unsupported_tier is None:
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

    async def _start_and_run_turn(self, service_tier: str | None, deadline: float) -> dict:
        if time.monotonic() >= deadline:
            raise TimeoutError
        self.usage.requested_tier = service_tier
        self.turn_id = None
        # A late start reply can still identify a turn that detach needs to interrupt.
        self.start_call = asyncio.create_task(
            self.rpc.call("turn/start", self._turn_start_params(service_tier), timeout=None)
        )
        response = await asyncio.shield(self.start_call)
        self.turn_id = turn_id(response)
        if self.turn_id is None:
            raise RpcError("Codex app-server returned an invalid turn ID")
        return await self.events(deadline)

    def snapshot(self) -> dict:
        return {"session_id": self.sid, "turn_id": self.turn_id, **self.usage.snapshot()}

    def result(self, status: int, reason: str = "", detail: str = "") -> dict:
        return {
            "status": status, "reason": reason, "detail": detail, "session_id": self.sid,
            "final": self.final, "metrics": self.usage.snapshot(),
        }

    async def run(self) -> dict:
        self.usage.started = time.monotonic()
        timeout_sec = self.request.get("timeout_sec")
        if timeout_sec is None:
            timeout_sec = DEFAULT_TURN_TIMEOUT_SEC
        deadline = self.usage.started + timeout_sec
        if self.sid and self.rpc.routes.setdefault(self.sid, self.route) is not self.route:
            return self.result(74, "session_busy")
        try:
            async with asyncio.timeout(deadline - time.monotonic()):
                candidates = self.tier_candidates
                index = 0
                while True:
                    current_tier = candidates[index] if index < len(candidates) else None
                    remaining = candidates[index + 1:] if index < len(candidates) else ()
                    self.usage.requested_tier = current_tier
                    try:
                        thread_response = await self.open_thread(_thread_params(self.request, current_tier))
                        if was_service_tier_silently_dropped(thread_response, current_tier, remaining):
                            self._mark_tier_unsupported(current_tier)
                            self.usage.resolved_tier = None
                            index += 1
                        break
                    except RpcRejected as exc:
                        if current_tier and should_fallback_service_tier(str(exc), current_tier, remaining):
                            self._mark_tier_unsupported(current_tier)
                            index += 1
                            continue
                        raise

                while True:
                    current_tier = candidates[index] if index < len(candidates) else None
                    remaining = candidates[index + 1:] if index < len(candidates) else ()
                    try:
                        outcome = await self._start_and_run_turn(current_tier, deadline)
                    except RpcRejected as exc:
                        if current_tier and should_fallback_service_tier(str(exc), current_tier, remaining):
                            self._mark_tier_unsupported(current_tier)
                            self.usage.resolved_tier = None
                            index += 1
                            continue
                        raise
                    if (
                        outcome["status"] != 0
                        and outcome["reason"] == "turn_failed"
                        and not self.usage.steps
                        and not self.final
                        and current_tier
                        and should_fallback_service_tier(outcome["detail"], current_tier, remaining)
                    ):
                        self._mark_tier_unsupported(current_tier)
                        self.usage.resolved_tier = None
                        self.deltas.clear()
                        index += 1
                        continue
                    return outcome
        except TimeoutError:
            return self.result(124, "turn_timeout")
        except OSError as exc:
            return self.result(75, "app_server_error", str(exc))
        except (KeyError, TypeError, ValueError) as exc:
            return self.result(75, "app_server_protocol_error", str(exc))

    async def open_thread(self, params: dict) -> dict:
        method = "thread/start"
        if self.sid:
            method = "thread/resume"
            params.update(threadId=self.sid, excludeTurns=True)
        response = await self.rpc.call(method, params, timeout=None)
        if isinstance(model := response.get("model"), str) and model.strip():
            self.resolved_model = model.strip()
            self.usage.model = self.resolved_model
        if (resolved := normalize_service_tier(response.get("serviceTier"))) is not None:
            self.usage.resolved_tier = resolved
        thread = response["thread"]
        sid = thread["id"]
        if not isinstance(sid, str) or not sid or (self.sid and self.sid != sid):
            raise RpcError("Codex returned an unexpected session ID")
        if Path(thread.get("cwd", self.request["cwd"])).resolve() != Path(self.request["cwd"]):
            raise RpcError("Codex thread does not match the requested working directory")
        if self.rpc.routes.setdefault(sid, self.route) is not self.route:
            raise RpcError("Codex returned a session that is already running")
        self.sid = sid
        return response

    async def events(self, deadline: float) -> dict:
        while (message := await self.route.queue.get()) is not None:
            if time.monotonic() >= deadline:
                self.route.queue.put_nowait(message)
                raise TimeoutError
            method, params = message["method"], message["params"]
            sid = thread_id(params)
            matches = sid == self.sid and params.get("turnId") in (None, self.turn_id)
            if "id" in message:
                if (matches or sid != self.sid) and method in APPROVAL_METHODS:
                    if await self.handle_approval(message, params, deadline):
                        return self.result(1, "turn_loop_breaker")
                else:
                    self.rpc.respond(message)
            elif method == "thread/tokenUsage/updated" and (matches or sid != self.sid):
                if isinstance(usage := params.get("tokenUsage"), dict):
                    self.usage.update(sid, usage)
            elif matches and method == "item/agentMessage/delta":
                item_id, delta = params.get("itemId"), params.get("delta")
                if isinstance(item_id, str) and isinstance(delta, str):
                    self.deltas.setdefault(item_id, []).append(delta)
            elif (matches or sid != self.sid) and method in ("item/started", "item/completed"):
                if isinstance(item := params.get("item"), dict):
                    self.usage.record_step(sid, params, item)
                    if method == "item/completed":
                        if matches:
                            self.record_message(item)
                        if self.command_failed_repeatedly(sid, item):
                            return self.result(1, "turn_loop_breaker")
            elif (matches or sid != self.sid) and method == "thread/compacted":
                key = (sid, turn_id(params))
                notices = self.usage.compaction_notices
                notices[key] = notices.get(key, 0) + 1
            elif matches and method == "thread/settings/updated":
                if (resolved := normalize_service_tier(params.get("serviceTier"))) is not None:
                    self.usage.resolved_tier = resolved
                if isinstance(model := params.get("model"), str) and model.strip():
                    self.resolved_model = model.strip()
                    self.usage.model = self.resolved_model
            elif matches and method == "turn/completed":
                completed = params.get("turn")
                if isinstance(completed, dict) and completed.get("id") == self.turn_id:
                    return self.complete(completed)
        raise RpcError("Codex app-server closed its stream")

    async def handle_approval(self, message: dict, params: dict, deadline: float) -> bool:
        approval = asyncio.create_task(self.approve(message["method"], params))
        try:
            await asyncio.wait((approval, self.rpc.reader), return_when=asyncio.FIRST_COMPLETED)
            if self.rpc.reader.done():
                raise RpcError("Codex app-server closed its stream")
            if time.monotonic() >= deadline:
                raise TimeoutError
            payload, accepted = approval.result()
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
            self.usage.approval_green += 1
            self.approval_denials = 0
        else:
            self.usage.approval_red += 1
            self.approval_denials += 1
        return self.approval_denials >= MAX_CONSECUTIVE_APPROVAL_DENIALS

    def command_failed_repeatedly(self, sid: str, item: dict) -> bool:
        if item.get("type") != "commandExecution":
            return False
        item_id = item.get("id")
        if isinstance(item_id, str):
            pair = (sid, item_id)
            if pair in self.completed_commands:
                return False
            self.completed_commands.add(pair)
        exit_code = item.get("exitCode")
        failed = item.get("status") == "failed" or (type(exit_code) is int and exit_code != 0)
        command = item.get("command")
        signature = (sid, item.get("cwd"), command) if failed and isinstance(command, str) and command else None
        if signature is None:
            self.command_failures = 0
        elif signature == self.last_failed_command:
            self.command_failures += 1
        else:
            self.command_failures = 1
        self.last_failed_command = signature
        return self.command_failures >= MAX_CONSECUTIVE_CMD_FAILURES

    def record_message(self, item) -> None:
        if not isinstance(item, dict) or item.get("type") != "agentMessage" or item.get("phase") == "commentary":
            return
        text, item_id = item.get("text"), item.get("id")
        if isinstance(text, str) and text:
            self.final = text
        elif isinstance(item_id, str) and item_id in self.deltas:
            self.final = "".join(self.deltas[item_id])

    def complete(self, turn: dict) -> dict:
        items = turn.get("items")
        if isinstance(items, list):
            for item in items:
                self.record_message(item)
        if turn.get("status") != "completed":
            return self.result(1, "turn_failed", str(turn.get("error") or turn.get("status"))[:500])
        return self.result(0)

    async def detach(self) -> None:
        self.route.detaching = True
        while not self.route.queue.empty():
            message = self.route.queue.get_nowait()
            if message and "id" in message:
                with suppress(OSError, ValueError):
                    self.rpc.respond(message)
        interrupted = set()
        start = self.start_call
        while True:
            active = self.route.active - interrupted
            if active:
                results = await asyncio.gather(*(
                    self.rpc.call("turn/interrupt", {"threadId": sid, "turnId": turn}, timeout=DETACH_TIMEOUT_SEC)
                    for sid, turn in active
                ), return_exceptions=True)
                if any(isinstance(result, OSError) for result in results):
                    self.stop_pool()
                interrupted.update(active)
            elif start is not None and not any(sid == self.sid for sid, _ in interrupted | self.route.completed):
                try:
                    response = await asyncio.wait_for(asyncio.shield(start), DETACH_TIMEOUT_SEC)
                    if turn_id(response) is None:
                        self.stop_pool()
                except TimeoutError:
                    self.stop_pool()
                except OSError:
                    pass
                start = None
            else:
                break
        threads = [sid for sid, route in self.rpc.routes.items() if route is self.route]
        for sid in threads:
            del self.rpc.routes[sid]
        if self.start_call is not None:
            self.start_call.cancel()
            await asyncio.gather(self.start_call, return_exceptions=True)
        await asyncio.gather(*(
            self.rpc.call("thread/unsubscribe", {"threadId": sid}, timeout=DETACH_TIMEOUT_SEC) for sid in threads
        ), return_exceptions=True)
