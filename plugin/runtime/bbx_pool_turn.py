#!/usr/bin/env python3
"""Run one text-only turn and reduce its app-server stream to the final result."""

import asyncio
from collections import defaultdict
from contextlib import nullcontext, suppress
import math
import os
from pathlib import Path
import re
import time

from bbx_pool_home import PROFILE_READER, PROFILE_WORKER, worker_tmpdir
from bbx_pool_policy import SessionState, session_busy_lock
from bbx_pool_rpc import RpcError, RpcRejected, error_summary, message_thread, spawn_parent, spawn_receivers
from guards.defaults import (
    DEFAULT_IDLE_TIMEOUT_SEC, DEFAULT_MAX_CONSEC_NET_ERRS, DEFAULT_MAX_WALL_SEC, DEFAULT_TOOL_MAX_SEC,
    MODEL_NAME_PATTERN, ROLE_DEFAULTS,
)
from guards.policy import PATROL_STRIP_ENV_VARS, patrol_permission_profile, review_sandbox_cwd
from guards.pool_approval import APPROVAL_METHODS, ApprovalPolicy, operation

EFFORTS = ("low", "medium", "high", "xhigh", "max")
ACTIONS = {
    "sol": "sol_worker_run", "astra": "astra_worker_run",
    "reviewer": "reviewer_run", "plan-audit": "plan_audit_run", "patrol": "patrol_run",
}
PROFILE_PATROL = "bbx_patrol"
PROFILE_PATROL_READONLY = "bbx_patrol_readonly"
PROMPTS = Path(__file__).resolve().parent / "prompts"
MODEL_NAME = re.compile(MODEL_NAME_PATTERN)
OUTPUT_EVENTS = {
    "item/commandExecution/outputDelta", "item/fileChange/outputDelta",
    "command/exec/outputDelta", "process/outputDelta",
}
ITEM_EVENTS = ("item/started", "item/completed")
TURN_ID_GRACE_SEC = 1
INTERRUPT_TIMEOUT_SEC = 5


NET_ERR_PAT = re.compile(
    r"(failed to refresh available models: request timed out|"
    r"failed to connect to Responses WebSocket|"
    r"\bReconnecting(?:\.\.\.|…)|"
    r"rmcp::transport::worker:.*Transport channel closed|"
    r"stream disconnected before completion)",
    re.I,
)
NETWORK_ERROR_TYPES = {
    "httpConnectionFailed", "responseStreamConnectionFailed", "responseStreamDisconnected",
    "responseTooManyFailedAttempts",
}
TOOL_TYPES = {
    "commandExecution", "command_execution", "mcpToolCall", "mcp_tool_call",
    "dynamicToolCall", "dynamic_tool_call", "collabAgentToolCall", "collabToolCall",
    "collab_agent_tool_call", "collab_tool_call", "webSearch", "web_search",
}


def watchdog_limits(request=None):
    request = request or {}
    limits = {}
    for key, name, default in (
        ("max_wall_sec", "CODEX_MAX_WALL_SEC", DEFAULT_MAX_WALL_SEC),
        ("idle_timeout_sec", "CODEX_IDLE_TIMEOUT_SEC", DEFAULT_IDLE_TIMEOUT_SEC),
        ("tool_max_sec", "CODEX_TOOL_MAX_SEC", DEFAULT_TOOL_MAX_SEC),
        ("max_consec_net_errs", "CODEX_MAX_CONSEC_NET_ERRS", DEFAULT_MAX_CONSEC_NET_ERRS),
    ):
        raw = request.get(key, os.environ.get(name))
        try:
            value = type(default)(raw)
        except (TypeError, ValueError, OverflowError):
            value = default
        limits[key] = value if math.isfinite(value) and value > 0 else default
    return limits


def watchdog_deadline(limits, started, last_progress, active_tools):
    if active_tools:
        deadline, reason = min(active_tools.values()) + limits["tool_max_sec"], "tool_deadlock_timeout"
    else:
        deadline, reason = last_progress + limits["idle_timeout_sec"], "idle_timeout"
    wall = limits["max_wall_sec"]
    if wall > 0 and started + wall <= deadline:
        return started + wall, "wall_clock_exceeded"
    return deadline, reason


def _hashable(value):
    try:
        hash(value)
    except TypeError:
        return False
    return True


def event_params(message):
    if not isinstance(message, dict) or not isinstance(message.get("method"), str):
        return None
    params = message.get("params", {})
    if not isinstance(params, dict):
        return None
    thread = params.get("thread")
    if thread is not None and not isinstance(thread, dict):
        return None
    sid = message_thread(params)
    if sid is not None and not isinstance(sid, str):
        return None
    return params


def track_tool(active_tools, item, completed, now, *, thread=None):
    if not isinstance(item, dict):
        return
    kind, item_id = item.get("type"), item.get("id")
    if isinstance(kind, str) and kind in TOOL_TYPES and item_id is not None:
        key = (thread, kind, item_id)
        if not _hashable(key):
            return
        if completed:
            active_tools.pop(key, None)
        else:
            active_tools.setdefault(key, now)


def generation_speed(output_tokens, elapsed, tool_exec_sec):
    return round(output_tokens / max(elapsed - tool_exec_sec, 0.001), 2)


def token_counts(usage):
    counts = {}
    for name, upstream in (("output_tokens", "outputTokens"), ("input_tokens", "inputTokens"),
                           ("cached_input_tokens", "cachedInputTokens")):
        try:
            value = int(usage.get(upstream) or usage.get(name) or 0)
        except (TypeError, ValueError, OverflowError):
            value = 0
        counts[name] = value if 0 <= value < 2**64 else 0
    return counts


def cache_hit_rate(input_tokens, cached_tokens):
    if input_tokens > 0:
        return round(100.0 * min(cached_tokens, input_tokens) / input_tokens, 1)
    return None


class ToolOutput:
    def __init__(self):
        self.deltas = defaultdict(int)
        self.aggregated = defaultdict(int)

    def add_delta(self, key, output):
        if isinstance(output, str) and _hashable(key):
            self.deltas[key] += len(output.encode("utf-8", "replace"))

    def observe_item(self, key, item):
        if (isinstance(item, dict) and item.get("type") in ("commandExecution", "command_execution")
                and _hashable(key)):
            output = item.get("aggregatedOutput") or item.get("aggregated_output")
            if isinstance(output, str):
                self.aggregated[key] = max(self.aggregated[key], len(output.encode("utf-8", "replace")))

    def total(self):
        return sum(max(self.deltas.get(key, 0), self.aggregated.get(key, 0))
                   for key in self.deltas.keys() | self.aggregated.keys())


def is_network_error(message, info=None):
    info_types = info if isinstance(info, dict) else (info,) if isinstance(info, str) else ()
    return bool(NETWORK_ERROR_TYPES.intersection(info_types) or NET_ERR_PAT.search(message))


def role_settings(role, effort, model=None, readonly=None, *, service_tier=None):
    """Resolve role defaults or use the model and tier paired by the client."""
    default_model, default_effort, tier = ROLE_DEFAULTS[role]
    is_readonly = role == "plan-audit" or readonly is True
    if model not in (None, "") and (not isinstance(model, str) or not MODEL_NAME.fullmatch(model)):
        raise ValueError("Invalid Codex model name")
    if service_tier is not None and (not isinstance(service_tier, str) or not service_tier):
        raise ValueError("Invalid Codex service tier")
    if not model:
        alias = "sol" if role in ("sol", "patrol") else "astra"
        model = os.environ.get(f"CODEX_{alias.upper()}_MODEL") or default_model
    elif service_tier is None:
        if model in ("sol", "astra"):
            default_model, _, tier = ROLE_DEFAULTS[model]
            model = os.environ.get(f"CODEX_{model.upper()}_MODEL") or default_model
        else:
            tier = ROLE_DEFAULTS["sol" if "sol" in model.lower() else "astra"][2]
    if effort is not None and (role not in ("reviewer", "plan-audit", "patrol") or effort not in EFFORTS):
        raise ValueError("Unsupported reasoning effort")
    return model, effort or default_effort, service_tier or tier, is_readonly


def instructions(readonly, role=None):
    name = "WORKER_AGENTS.md"
    if role == "patrol":
        name = "PATROL_SKEPTIC_PROMPT.md" if readonly else "PATROL_EXPLORER_PROMPT.md"
    elif readonly:
        name = "REVIEWER_PROMPT.md"
    elif role == "reviewer":
        name = "CODE_REVIEW_PROMPT.md"
    return (PROMPTS / name).read_text(encoding="utf-8")


def review_role(role):
    return role in ("reviewer", "patrol")


def require_managed_checkout(role, readonly, cwd):
    if review_role(role) and not readonly and not review_sandbox_cwd(cwd):
        raise ValueError("Executable review requires a managed review checkout")


def permission_profile(role, readonly):
    if role == "patrol":
        return PROFILE_PATROL_READONLY if readonly else PROFILE_PATROL
    return PROFILE_READER if readonly else PROFILE_WORKER


def patrol_turn_config(config, cwd, repo, readonly):
    profile = permission_profile("patrol", readonly)
    return {
        "permissions": {profile: patrol_permission_profile(config, cwd, repo, readonly)},
        "shell_environment_policy": {"exclude": list(PATROL_STRIP_ENV_VARS)},
        "features": {"multi_agent": False},
    }


def resolved_tier(tier):
    return {"priority": "fast", "fast": "fast", "ultrafast": "ultrafast", "flex": "flex",
            "default": "default", "standard": "default"}.get(tier, "unknown")


class Turn:
    def __init__(self, rpc, config, request):
        self.rpc = rpc
        self.config = config
        self.cwd = str(Path(request["cwd"]).resolve(strict=True))
        self.role = request["role"]
        self.sid = request.get("session_id") or ""
        self.prompt = request["prompt"]
        self.schema = request.get("output_schema")
        if not isinstance(self.prompt, str) or (self.schema is not None and not isinstance(self.schema, dict)):
            raise ValueError("Turn requires a text prompt and an optional output schema")
        readonly = request.get("readonly")
        if self.role == "reviewer" and readonly is None and not review_sandbox_cwd(self.cwd):
            readonly = True
        self.model, self.effort, self.tier, self.readonly = role_settings(
            self.role, request.get("effort"), request.get("model"), readonly,
            service_tier=request.get("service_tier"),
        )
        self.patrol = self.role == "patrol"
        require_managed_checkout(self.role, self.readonly, self.cwd)
        self.profile = permission_profile(self.role, self.readonly)
        self.policy = ApprovalPolicy(config, self.cwd, request.get("repo"), self.readonly, role=self.role)
        self.queue = asyncio.Queue()
        self.turn_id = None
        self.turn_sent = False
        self.terminal = False
        self.state = None
        self.rc = 0
        self.anomaly_reason = ""
        self.anomaly_detail = ""
        self.rollout = ""
        self.final = ""
        self.tool_output = ToolOutput()
        self.message_deltas = defaultdict(list)
        self.compaction_items = set()
        self.compacted = 0
        self.counted = 0
        self.children = set()
        self.usage_events = set()
        self.active_commands = {}
        self.consec_net_errs = 0
        self.limits = watchdog_limits(request)
        self.command_exec_started = None
        self.tool_exec_sec = 0.0
        self.metrics = dict.fromkeys((
            "output_tokens", "input_tokens", "cached_input_tokens", "compaction_count",
            "subagent_spawns", "approval_green", "approval_red", "suppressed_output_bytes",
        ), 0)
        self.metrics.update(requested_tier=self.tier, resolved_tier="unknown", effort=self.effort, model=self.model)
        self.started = time.monotonic()
        self.last_progress = self.started

    def snapshot(self):
        now = time.monotonic()
        elapsed = max(now - self.started, 0.0)
        tool_exec_sec = self.tool_exec_sec
        in_tool = bool(self.active_commands) or self.command_exec_started is not None
        if self.command_exec_started is not None:
            tool_exec_sec += max(now - self.command_exec_started, 0.0)
        gen_raw = max(elapsed - tool_exec_sec, 0.0)
        out_tokens = int(self.metrics.get("output_tokens") or 0)
        in_tokens = int(self.metrics.get("input_tokens") or 0)
        cached_tokens = int(self.metrics.get("cached_input_tokens") or 0)
        cache_hit = cache_hit_rate(in_tokens, cached_tokens)
        tok_per_sec = round(out_tokens / gen_raw, 2) if (out_tokens > 0 and gen_raw >= 0.25) else 0.0
        resolved_tier = self.metrics.get("resolved_tier") or "unknown"
        tier = resolved_tier if resolved_tier != "unknown" else self.tier
        return {
            "role": self.role,
            "model": self.model,
            "effort": self.effort,
            "tier": tier,
            "readonly": bool(self.readonly),
            "in_tool": in_tool,
            "elapsed_ms": round(elapsed * 1000),
            "gen_ms": round(gen_raw * 1000),
            "output_tokens": out_tokens,
            "tok_per_sec": tok_per_sec,
            "cache_hit_rate": cache_hit,
        }

    def result(self, fallback=False):
        now = time.monotonic()
        elapsed = now - self.started
        tool_exec_sec = self.tool_exec_sec
        if self.command_exec_started is not None:
            tool_exec_sec += now - self.command_exec_started
        self.metrics["tok_per_sec"] = generation_speed(self.metrics["output_tokens"], elapsed, tool_exec_sec)
        in_tokens = int(self.metrics.get("input_tokens") or 0)
        cached_tokens = int(self.metrics.get("cached_input_tokens") or 0)
        if (hit_rate := cache_hit_rate(in_tokens, cached_tokens)) is not None:
            self.metrics["cache_hit_rate"] = hit_rate
        self.metrics["suppressed_output_bytes"] = self.tool_output.total()
        anomaly = self.anomaly_reason or {74: "session_busy", 79: "compaction_escalation"}.get(
            self.rc, "turn_failed" if self.rc else "",
        )
        result = {"status": self.rc, "anomaly_reason": anomaly,
                  "session_id": self.sid, "final": self.final, "rollout": self.rollout,
                  "metrics": self.metrics, "fallback": fallback, "duration_ms": round(elapsed * 1000)}
        if self.rc:
            result["anomaly_detail"] = self.anomaly_detail
        return result

    def claim_session(self):
        if self.sid not in self.rpc.routes:
            with suppress(BlockingIOError):
                return session_busy_lock(self.config, self.sid)
        self.rc = 74
        return None

    async def run(self):
        resume = bool(self.sid)
        session_lock = None
        attached = False
        wall = self.limits["max_wall_sec"]
        wall_budget = asyncio.timeout(wall - (time.monotonic() - self.started) if wall else None)
        try:
            async with wall_budget:
                if resume:
                    session_lock = self.claim_session()
                    if session_lock is None:
                        return self.result()
                    self.state = SessionState(self.config, self.sid, self.cwd)
                params = {
                    "model": self.model, "cwd": self.cwd, "serviceTier": self.tier,
                    "approvalPolicy": "never" if self.readonly or self.patrol else "on-request",
                    # Codex 0.170.0 accepts one selector. Named profiles retain filesystem deny rules.
                    "permissions": self.profile, "developerInstructions": instructions(self.readonly, self.role),
                    "config": {"model_reasoning_effort": self.effort},
                }
                config = params["config"]
                if self.readonly or review_role(self.role):
                    config["project_doc_max_bytes"] = 0
                if self.readonly:
                    config["features"] = {"multi_agent": False}
                if self.patrol:
                    config.update(patrol_turn_config(self.config, self.cwd, self.policy.repo, self.readonly))
                if not self.readonly:
                    config.setdefault("shell_environment_policy", {})["set"] = {
                        "TMPDIR": str(worker_tmpdir(self.cwd)),
                    }
                if resume:
                    params.update(threadId=self.sid, excludeTurns=True)
                    self.rpc.routes[self.sid] = self.queue
                    attached = True
                before = time.monotonic()
                response = await self.rpc.call("thread/resume" if resume else "thread/start", params)
                self.metrics["spawn_ms"] = round((time.monotonic() - before) * 1000, 3)
                self.metrics["resolved_tier"] = resolved_tier(response.get("serviceTier"))
                thread = response["thread"]
                if Path(thread.get("cwd", self.cwd)).resolve() != Path(self.cwd) or (resume and self.sid != thread["id"]):
                    raise ValueError("Codex thread does not match the requested workspace or session")
                self.sid = thread["id"]
                self.rollout = thread.get("path") or ""
                if not resume:
                    session_lock = self.claim_session()
                    if session_lock is None:
                        return self.result()
                    self.rpc.routes[self.sid] = self.queue
                    attached = True
                self.state = self.state or SessionState(self.config, self.sid, self.cwd)
                self.state.begin(self.role, resume, readonly=self.readonly)
                self.metrics["compaction_count"] = self.state.data.get("compaction_count", 0)
                params = {
                    "threadId": self.sid, "input": [{"type": "text", "text": self.prompt}],
                    "effort": self.effort, "serviceTier": self.tier,
                }
                if self.schema is not None:
                    params["outputSchema"] = self.schema
                self.turn_sent = True
                try:
                    response = await self.rpc.call("turn/start", params)
                except RpcRejected as exc:
                    self.turn_sent = False
                    self.rc, self.anomaly_detail = 75, error_summary(exc)
                    return self.result()
                turn_id = response["turn"]["id"]
                if not isinstance(turn_id, str) or not turn_id:
                    raise RpcError("Codex app-server returned an invalid turn ID")
                self.turn_id = turn_id
                self.last_progress = time.monotonic()
                await self.events()
                return self.result()
        except TimeoutError:
            if wall_budget.expired():
                self.rc, self.anomaly_reason = 75, "wall_clock_exceeded"
                return self.result()
            self.rc, self.anomaly_reason = (75 if self.turn_sent else 69), "app_server_timeout"
            return self.result(fallback=not self.turn_sent)
        except (OSError, RpcError, KeyError) as exc:
            self.rc = 75 if self.turn_sent else 69
            self.anomaly_detail = error_summary(exc)
            disconnected = isinstance(exc, OSError) or any(
                text in str(exc).lower() for text in ("disconnect", "closed", "broken pipe")
            )
            self.anomaly_reason = "app_server_disconnect" if disconnected else "turn_failed"
            return self.result(fallback=not self.turn_sent)
        finally:
            try:
                if self.turn_sent and not self.terminal:
                    await self.interrupt()
            finally:
                with session_lock if session_lock is not None else nullcontext():
                    if attached:
                        await self.detach()

    async def detach(self):
        # The RPC reader can bind descendants before the Turn consumes their spawn events.
        threads = [sid for sid, queue in self.rpc.routes.items() if queue is self.queue]
        for sid in threads:
            self.rpc.routes.pop(sid)
        while not self.queue.empty():
            message = self.queue.get_nowait()
            if message and "id" in message:
                with suppress(OSError, RpcError):
                    self.rpc.respond(message)

        async def unsubscribe(sid):
            with suppress(RpcError, TimeoutError, OSError):
                await self.rpc.call("thread/unsubscribe", {"threadId": sid}, timeout=2)

        pending = asyncio.gather(*(unsubscribe(sid) for sid in threads))
        try:
            await asyncio.shield(pending)
        except asyncio.CancelledError:
            await pending
            raise

    async def events(self):
        while not self.terminal and not self.rc:
            deadline, reason = watchdog_deadline(self.limits, self.started, self.last_progress, self.active_commands)
            try:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError
                message = await asyncio.wait_for(self.queue.get(), remaining)
            except TimeoutError:
                self.rc, self.anomaly_reason = 75, reason
                return
            if message is None:
                self.terminal = True
                self.rc, self.anomaly_reason = 75, "app_server_disconnect"
                return
            self.handle(message)

    async def interrupt(self):
        try:
            if self.turn_id is None:
                # The start response may be lost when its waiting task is cancelled.
                with suppress(TimeoutError):
                    async with asyncio.timeout(TURN_ID_GRACE_SEC):
                        while self.turn_id is None and not self.terminal:
                            self._interrupt_event(await self.queue.get())
                if self.turn_id is None or self.terminal:
                    return
            # The turn can complete before the interrupt request is processed.
            with suppress(RpcError, TimeoutError):
                await self.rpc.call("turn/interrupt", {"threadId": self.sid, "turnId": self.turn_id},
                                    timeout=INTERRUPT_TIMEOUT_SEC)
            async with asyncio.timeout(INTERRUPT_TIMEOUT_SEC):
                while not self.terminal:
                    self._interrupt_event(await self.queue.get())
        except (TimeoutError, OSError):
            await self.rpc.close()

    def _interrupt_event(self, message):
        if message is None:
            self.terminal = True
            return
        params = event_params(message)
        if params is None:
            return
        if "id" in message:
            self.rpc.respond(message)
            return
        method = message["method"]
        if method not in ("turn/started", "turn/completed") or message_thread(params) not in (None, self.sid):
            return
        turn = params.get("turn")
        turn_id = turn.get("id") if isinstance(turn, dict) else None
        if not isinstance(turn_id, str) or not turn_id:
            return
        if method == "turn/completed" and self.turn_id in (None, turn_id):
            self.terminal = True
        elif method == "turn/started" and self.turn_id is None:
            self.turn_id = turn_id

    def handle(self, message):
        params = event_params(message)
        if params is None:
            return
        method = message["method"]
        msg_thread = message_thread(params)
        if method == "thread/started":
            parent = spawn_parent(params)
            if isinstance(parent, str) and (parent == self.sid or parent in self.children):
                self.register_child(msg_thread)
        is_child = msg_thread in self.children
        if not is_child and (msg_thread not in (None, self.sid) or params.get("turnId") not in (None, self.turn_id)):
            if "id" in message:
                self.rpc.respond(message)
            return
        if not is_child and method == "error" and "id" not in message:
            error = params.get("error") or {}
            detail = error_summary(error, include_info=True)
            self.anomaly_detail = detail or self.anomaly_detail
            text = error.get("message") if isinstance(error, dict) else error
            info = error.get("codexErrorInfo") if isinstance(error, dict) else None
            if params.get("willRetry") or is_network_error(str(text or ""), info):
                self.consec_net_errs += 1
                if self.consec_net_errs >= self.limits["max_consec_net_errs"]:
                    self.rc, self.anomaly_reason = 75, "upstream_network_errors"
                return
        self.last_progress = time.monotonic()
        if not is_child:
            self.consec_net_errs = 0
        thread = msg_thread if is_child else self.sid
        if "id" in message:
            self.approval(message, params)
        elif method in OUTPUT_EVENTS:
            item_id = params.get("itemId")
            if item_id is None:
                item_id = params.get("processId")
            self.tool_output.add_delta((thread, item_id), params.get("delta") or params.get("chunk"))
        elif method == "item/agentMessage/delta" and not is_child:
            item_id, delta = params.get("itemId"), params.get("delta")
            if _hashable(item_id) and isinstance(delta, str):
                self.message_deltas[item_id].append(delta)
        elif method == "thread/tokenUsage/updated":
            self.token_usage(thread, params.get("tokenUsage"))
        elif method in ITEM_EVENTS:
            self.item(params.get("item"), method == "item/completed", child=msg_thread if is_child else None)
        elif method == "turn/completed":
            self._complete(params.get("turn"), child=msg_thread if is_child else None)
        elif is_child:
            return
        elif method == "thread/compacted":
            self.compacted += 1
            self.check_compactions()
        elif method == "thread/started":
            self.rollout = (params.get("thread") or {}).get("path") or self.rollout

    def _complete(self, turn, *, child=None):
        if not isinstance(turn, dict):
            return
        if child is None:
            if not self.turn_id or turn.get("id") != self.turn_id or not isinstance(turn.get("status"), str):
                return
            self.terminal = True
        items = turn.get("items")
        if isinstance(items, list):
            for item in items:
                self.item(item, True, child=child)
        if child is not None:
            for key in [key for key in self.active_commands if key[0] == child]:
                del self.active_commands[key]
            self.update_tool_time(time.monotonic())
        elif turn["status"] != "completed":
            detail = error_summary(turn.get("error"), include_info=True)
            self.anomaly_detail = detail or self.anomaly_detail
            self.rc = self.rc or 1

    def register_child(self, child):
        if child and child != self.sid and self.rpc.routes.setdefault(child, self.queue) is self.queue:
            self.children.add(child)
            self.metrics["subagent_spawns"] = len(self.children)

    def token_usage(self, thread, usage):
        if not isinstance(usage, dict) or not isinstance(last := usage.get("last"), dict):
            return
        total = usage.get("total")
        total_tokens = total.get("totalTokens") if isinstance(total, dict) else None
        key = (thread, total_tokens)
        # Without a cumulative count, the incremental usage cannot be deduplicated.
        if total_tokens is not None and _hashable(key):
            if key in self.usage_events:
                return
            self.usage_events.add(key)
        for name, value in token_counts(last).items():
            self.metrics[name] += value

    def update_tool_time(self, now):
        if self.active_commands:
            if self.command_exec_started is None:
                self.command_exec_started = now
        elif self.command_exec_started is not None:
            self.tool_exec_sec += max(now - self.command_exec_started, 0.0)
            self.command_exec_started = None

    def item(self, item, completed, *, child=None):
        if not isinstance(item, dict):
            return
        kind, item_id = item.get("type"), item.get("id")
        if not isinstance(kind, str) or not _hashable(item_id):
            return
        thread = self.sid if child is None else child
        now = time.monotonic()
        track_tool(self.active_commands, item, completed, now, thread=thread)
        self.update_tool_time(now)
        for receiver in spawn_receivers(item):
            self.register_child(receiver)
        if completed:
            self.tool_output.observe_item((thread, item_id), item)
        if child is not None:
            return
        if kind in ("contextCompaction", "ContextCompaction"):
            self.compaction_items.add(item_id)
            self.check_compactions()
        elif kind == "agentMessage" and completed:
            if item.get("phase") != "commentary":
                text = item.get("text")
                self.final = text if isinstance(text, str) and text else "".join(self.message_deltas.get(item_id, ()))

    def check_compactions(self):
        seen = max(len(self.compaction_items), self.compacted)
        while seen > self.counted and not self.rc:
            self.counted += 1
            self.rc = self.state.compact(self.role, readonly=self.readonly)
            self.metrics["compaction_count"] = self.state.data["compaction_count"]

    def approval(self, message, params):
        method = message["method"]
        if self.patrol:
            self.metrics["approval_red"] += 1
            self.rpc.respond(message, False)
            return
        if method not in APPROVAL_METHODS:
            self.metrics["approval_red"] += 1
            self.rpc.respond(message)
            return
        op = operation(method, params, self.cwd)
        tier = self.policy.classify(op)
        self.metrics["approval_" + tier] += 1
        self.rpc.respond(message, tier == "green")
