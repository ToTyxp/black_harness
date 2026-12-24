"""One routed app-server turn and its in-memory telemetry."""

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import asdict
import math
from pathlib import Path
import time

from contracts.ports.guard_contract import TurnSandboxPolicy
from contracts.policies.model_policy import DEFAULT_SERVICE_TIER_PREFERENCE, DEFAULT_TURN_TIMEOUT_SEC, WORKER_REASONING_EFFORTS
from contracts.ports.runner_contract import (
    MAX_CONSECUTIVE_APPROVAL_DENIALS, MAX_CONSECUTIVE_CMD_FAILURES, BudgetEnvelope, LiveTurnPublic, PoolBinding,
)
from contracts.primitives.json_strict import StrictJsonError, loads_strict
from vocab import BbxError, parse_branch_ref, parse_slice_id, short_branch_name
from vocab.protocol import TEMP_FAILURE_EXIT_CODE, TURN_TIMEOUT_EXIT_CODE

from ._defaults import DETACH_TIMEOUT_SEC
from ._turn_usage import TurnUsage
from .app_server import AppServer, RpcError, RpcRejected, TurnRoute, thread_id, turn_id
from .model_tiers import (
    normalize_service_tier as normalize_service_tier,
    resolve_service_tier_candidates as resolve_service_tier_candidates,
    should_fallback_service_tier as should_fallback_service_tier,
    was_service_tier_silently_dropped as was_service_tier_silently_dropped,
)
from .wire import APPROVAL_METHODS


DEFAULT_NEUTRAL_WORKER_INSTRUCTIONS = "Follow the task instructions and report the outcome accurately."


def _thread_params(request: dict, policy: TurnSandboxPolicy, service_tier: str | None) -> dict:
    config = {
        "features": {"multi_agent": policy.sandbox != "worktree" and bool(request.get("multi_agent"))},
        "default_permissions": policy.profile_name,
        "permissions": {policy.profile_name: {
            "filesystem": dict(policy.filesystem), "network": {"enabled": policy.network_access},
        }},
        "shell_environment_policy": {"inherit": "core", "set": dict(policy.env_set)},
    }
    if request.get("effort"):
        config["model_reasoning_effort"] = request["effort"]
    params = {
        "cwd": policy.cwd,
        "approvalPolicy": "on-request",
        "approvalsReviewer": "user",
        "developerInstructions": request["instructions"] or DEFAULT_NEUTRAL_WORKER_INSTRUCTIONS,
    }
    if policy.sandbox == "readonly":
        config["project_doc_max_bytes"] = 0
    if request.get("model"):
        params["model"] = request["model"]
    if service_tier:
        params["serviceTier"] = service_tier
    params["config"] = config
    return params


class SandboxMismatch(ValueError):
    """A security mismatch cannot authorize recovery of a draft."""


def _check_sandbox(sandbox: object, policy: TurnSandboxPolicy) -> None:
    if not isinstance(sandbox, dict) or sandbox.get("networkAccess") is not False:
        raise SandboxMismatch("Codex did not confirm disabled network access")
    roots = sandbox.get("writableRoots", [])
    if policy.sandbox == "readonly":
        if sandbox.get("type") != "readOnly" or roots != []:
            raise SandboxMismatch("Codex did not confirm a read-only sandbox")
        return
    # Codex implies cwd and can list explicitly writable children (e.g. .git) separately.
    if (sandbox.get("type") != "workspaceWrite" or sandbox.get("excludeSlashTmp") is not True
            or sandbox.get("excludeTmpdirEnvVar") is not True or not isinstance(roots, list)
            or not policy.turn_tmp or policy.turn_tmp not in roots
            or any(not isinstance(root, str) or policy.filesystem.get(root) != "write" for root in roots)):
        raise SandboxMismatch("Codex workspace sandbox does not match the frozen writable roots")


def _check_security(settings: dict, policy: TurnSandboxPolicy, *, opening: bool = False) -> None:
    for key, expected in (("approvalPolicy", "on-request"), ("approvalsReviewer", "user")):
        if (opening or key in settings) and settings.get(key) != expected:
            raise SandboxMismatch(f"Codex did not confirm {key}={expected}")
    if opening or "activePermissionProfile" in settings:
        profile = settings.get("activePermissionProfile")
        if isinstance(profile, dict) and profile.get("extends") is None:
            profile = profile.get("id")
        if profile != policy.profile_name:
            raise SandboxMismatch("Codex activePermissionProfile does not match the frozen turn profile")
    if "cwd" in settings and settings["cwd"] != policy.cwd:
        raise SandboxMismatch("Codex thread does not match the requested working directory")
    if opening or "sandbox" in settings:
        _check_sandbox(settings.get("sandbox"), policy)
    if "sandboxPolicy" in settings:
        _check_sandbox(settings["sandboxPolicy"], policy)


class BudgetRejected(ValueError):
    pass


def _envelope_ids(role: str, prompt: str) -> tuple[str | None, str | None]:
    """Only structured review and worker envelopes supply public identifiers."""
    if role not in ("review", "worker"):
        return None, None
    try:
        envelope = loads_strict(prompt)
        if not isinstance(envelope, dict):
            return None, None
        if role == "review":
            return short_branch_name(parse_branch_ref(envelope.get("branch"))), None
        return None, parse_slice_id(envelope.get("slice_id"))
    except (StrictJsonError, BbxError):
        return None, None


class Turn:
    def __init__(
        self,
        rpc: AppServer,
        request: dict,
        approve,
        stop_pool,
        default_effort: str | None = None,
        *,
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
        if (any(getattr(self.policy, key) != request.get(key) for key in ("role", "sandbox", "cwd", "repo", "graph_dir"))
                or self.policy.network_access or self.policy.env_set.get("TMPDIR") != self.policy.turn_tmp):
            raise ValueError("Inconsistent Codex sandbox policy")
        self.is_write = self.policy.sandbox == "worktree"
        self.branch, self.slice_id = _envelope_ids(self.policy.role, request["prompt"])
        self.pool_instance_id = pool_instance_id
        self.pool_exited = False
        self.detached = asyncio.Event()
        self.budget = BudgetEnvelope(**request["budget"]) if request.get("budget") is not None else None
        self.reserve_attempt = reserve_attempt
        self.confirm_start = confirm_start
        self.start_unknown = False
        self.attempt_id = self.budget.attempt_id if self.budget else None
        self.started_attempt_ids: list[str] = []
        self.previous_turns: set[tuple[str, str]] = set()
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
            policy_id=self.policy.policy_id,
        )
        self.command_failures = self.approval_denials = 0
        self.last_failed_command = None
        self.completed_commands = set()
        self.deltas = {}
        self.final = ""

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

    async def _start_and_run_turn(self, service_tier: str | None, deadline: float) -> dict:
        params = self._turn_start_params(service_tier)
        self._check_budget(params)
        if self.budget and self.attempt_id in self.started_attempt_ids:
            if self.reserve_attempt is None:
                raise BudgetRejected("No attempt allocator")
            self.attempt_id = await self.reserve_attempt(self.attempt_id)
            if self.attempt_id in self.started_attempt_ids:
                raise BudgetRejected("Attempt reservation reused")
            self._check_budget(params)
        if time.monotonic() >= deadline:
            raise TimeoutError
        self.usage.requested_tier = service_tier
        self.previous_turns = self.route.active | self.route.completed
        self.turn_id = None
        # A late start reply can still identify a turn that detach needs to interrupt.
        self.start_call = asyncio.create_task(
            self.rpc.call("turn/start", params, timeout=None)
        )
        self.start_unknown = self.budget is not None
        try:
            response = await asyncio.shield(self.start_call)
        except RpcRejected:
            self.start_unknown = False
            raise
        self.turn_id = turn_id(response)
        if self.turn_id is None:
            raise RpcError("Codex app-server returned an invalid turn ID")
        if self.budget:
            self.started_attempt_ids.append(self.attempt_id)
            self.start_unknown = False
            if self.confirm_start:
                binding = self.binding() if self.request.get("lease_id") else None
                await self.confirm_start(self.attempt_id, binding)
        self._check_settings(response)
        if isinstance(response.get("turn"), dict):
            self._check_settings(response["turn"])
        return await self.events(deadline)

    def _observed_ids(self) -> set[str]:
        observed = (self.route.active | self.route.completed) - self.previous_turns
        return {tid for sid, tid in observed if sid == self.sid}

    def _record_observed_start(self) -> None:
        # A started notification can precede a rejected, missing or late RPC reply.
        if self.budget and self.start_call and self.attempt_id and self.attempt_id not in self.started_attempt_ids:
            if self._observed_ids():
                self.started_attempt_ids.append(self.attempt_id)

    def binding(self) -> PoolBinding:
        return PoolBinding(self.pool_instance_id, self.sid, self.turn_id,
                           self.request["lease_id"], self.request["generation"])

    def snapshot(self, *, public: bool = False) -> dict:
        row = {
            "role": self.policy.role, "is_write": self.is_write,
            "repo": self.policy.repo, "repo_name": Path(self.policy.repo).name,
            "branch": self.branch, "slice_id": self.slice_id,
            "lease_id": self.request.get("lease_id"), "generation": self.request.get("generation"),
        }
        usage = {"session_id": self.sid, "turn_id": self.turn_id, **self.usage.snapshot()}
        if public:
            metrics = LiveTurnPublic.from_mapping(usage)
            return {**row, "sandbox": self.policy.sandbox, **(asdict(metrics) if metrics else {})}
        return {**row, "pool_instance_id": self.pool_instance_id, **usage}

    def result(self, status: int, reason: str = "", detail: str = "") -> dict:
        return {
            "status": status, "reason": reason, "detail": detail, "session_id": self.sid,
            "pool_instance_id": self.pool_instance_id, "turn_id": self.turn_id, "pool_exited": self.pool_exited,
            "started_attempt_ids": self.started_attempt_ids,
            "start_unknown": self.start_unknown,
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
                return await self._run_with_tiers(deadline)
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

    async def _run_with_tiers(self, deadline: float) -> dict:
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
                    outcome = await self._start_and_run_turn(tier, deadline)
                    if not (
                        outcome["status"] != 0
                        and outcome["reason"] == "turn_failed"
                        and not self.usage.steps
                        and not self.final
                        and should_fallback_service_tier(outcome["detail"], tier, remaining)
                    ):
                        return outcome
                    self.deltas.clear()
            except RpcRejected as exc:
                self._record_observed_start()
                if self.budget and self.route.active:
                    raise
                if not should_fallback_service_tier(str(exc), tier, remaining):
                    raise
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
        response = await self.rpc.call(method, params, timeout=None)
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

    async def events(self, deadline: float) -> dict:
        while (message := await self.route.queue.get()) is not None:
            if time.monotonic() >= deadline:
                self.route.queue.put_nowait(message)
                raise TimeoutError
            method, params = message["method"], message["params"]
            sid = thread_id(params)
            matches = sid == self.sid and params.get("turnId") in (None, self.turn_id)
            routed = matches or sid != self.sid
            if "id" in message:
                if routed and method in APPROVAL_METHODS:
                    if await self.handle_approval(message, params, deadline):
                        return self.result(1, "turn_loop_breaker")
                else:
                    self.rpc.respond(message)
            elif method == "thread/tokenUsage/updated" and routed:
                if isinstance(usage := params.get("tokenUsage"), dict):
                    self.usage.update(sid, usage)
            elif matches and method == "item/agentMessage/delta":
                item_id, delta = params.get("itemId"), params.get("delta")
                if isinstance(item_id, str) and isinstance(delta, str):
                    self.deltas.setdefault(item_id, []).append(delta)
            elif routed and method in ("item/started", "item/completed"):
                if self._record_item(sid, params, method == "item/completed", matches):
                    return self.result(1, "turn_loop_breaker")
            elif routed and method == "thread/settings/updated":
                settings = params.get("threadSettings", params)
                if not isinstance(settings, dict):
                    raise SandboxMismatch("Invalid Codex thread settings")
                if matches:
                    self._apply_thread_settings(settings)
                else:
                    self._check_settings(settings)
            elif matches and method == "turn/started" and isinstance(params.get("turn"), dict):
                self._check_settings(params["turn"])
            elif matches and method == "turn/completed":
                completed = params.get("turn")
                if isinstance(completed, dict) and completed.get("id") == self.turn_id:
                    self._check_settings(completed)
                    return self.complete(completed)
        raise RpcError("Codex app-server closed its stream")

    def _record_item(self, sid: str, params: dict, completed: bool, matches: bool) -> bool:
        item = params.get("item")
        if not isinstance(item, dict):
            return False
        self.usage.record_step(sid, params, item)
        if not completed:
            return False
        if matches:
            self.record_message(item)
        return self.command_failed_repeatedly(sid, item)

    async def handle_approval(self, message: dict, params: dict, deadline: float) -> bool:
        approval = asyncio.create_task(self.approve(message["method"], params))
        try:
            await asyncio.wait((approval, self.rpc.reader), return_when=asyncio.FIRST_COMPLETED)
            if self.rpc.reader.done():
                raise RpcError("Codex app-server closed its stream")
            if time.monotonic() >= deadline:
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
            self.usage.approval_green += 1
            self.approval_denials = 0
        else:
            self.usage.record_denial(rule)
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
                if any(isinstance(result, BaseException) for result in results):
                    self.stop_pool()
                else:
                    # Interrupt acknowledgements do not prove parent or child completion.
                    try:
                        async with asyncio.timeout(DETACH_TIMEOUT_SEC):
                            while active & self.route.active and not self.pool_exited:
                                self.route.completion.clear()
                                await self.route.completion.wait()
                    except TimeoutError:
                        self.stop_pool()
                interrupted.update(active)
            elif start is not None and not self._observed_ids():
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
        self._record_observed_start()
        if self.start_call and self.turn_id is None:
            ids = self._observed_ids()
            if len(ids) == 1:
                self.turn_id, = ids
        threads = [sid for sid, route in self.rpc.routes.items() if route is self.route]
        for sid in threads:
            del self.rpc.routes[sid]
        if self.start_call is not None:
            self.start_call.cancel()
            await asyncio.gather(self.start_call, return_exceptions=True)
        await asyncio.gather(*(
            self.rpc.call("thread/unsubscribe", {"threadId": sid}, timeout=DETACH_TIMEOUT_SEC) for sid in threads
        ), return_exceptions=True)
