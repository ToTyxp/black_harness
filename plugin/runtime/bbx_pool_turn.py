#!/usr/bin/env python3
"""Run one text-only turn and reduce its app-server stream to the final result."""

import asyncio
from collections import defaultdict
from contextlib import suppress
import os
from pathlib import Path
import time

from bbx_pool_home import PROFILE_READER, PROFILE_WORKER
from bbx_pool_policy import APPROVAL_METHODS, ApprovalPolicy, SessionState, operation
from bbx_pool_rpc import RpcError

EFFORTS = ("low", "medium", "high", "xhigh", "max")
ROLES = {
    "sol": ("gpt-6.2-sol", "xhigh", "ultrafast"),
    "astra": ("gpt-6.2-astra", "max", "fast"),
    "reviewer": ("gpt-6.2-astra", "medium", "fast"),
    "plan-audit": ("gpt-6.2-astra", "medium", "fast"),
}
ACTIONS = {
    "sol": "sol_worker_run", "astra": "astra_worker_run",
    "reviewer": "reviewer_run", "plan-audit": "plan_audit_run",
}
ANOMALIES = {73: "APPROVAL_GRAYZONE_ESCALATION", 75: "CODEX_UPSTREAM_TIMEOUT", 79: "SOL_COMPACTION_ESCALATION"}
PROMPTS = Path(__file__).resolve().parent / "prompts"
OUTPUT_EVENTS = {
    "item/commandExecution/outputDelta", "item/fileChange/outputDelta",
    "command/exec/outputDelta", "process/outputDelta",
}


def role_settings(role, effort):
    model, default, tier = ROLES[role]
    readonly = role in ("reviewer", "plan-audit")
    model = os.environ.get("CODEX_SOL_MODEL" if role == "sol" else "CODEX_ASTRA_MODEL") or model
    if effort is not None and (not readonly or effort not in EFFORTS):
        raise ValueError("Unsupported reasoning effort")
    return model, effort or default, tier, readonly


def instructions(readonly):
    return (PROMPTS / ("REVIEWER_PROMPT.md" if readonly else "WORKER_AGENTS.md")).read_text(encoding="utf-8")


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
        self.model, self.effort, self.tier, self.readonly = role_settings(self.role, request.get("effort"))
        self.profile = PROFILE_READER if self.readonly else PROFILE_WORKER
        self.policy = ApprovalPolicy(config, self.cwd, request.get("repo"), self.readonly)
        self.queue = asyncio.Queue()
        self.turn_id = None
        self.turn_sent = False
        self.terminal = False
        self.interrupt_finished = False
        self.pending_approval = None
        self.state = None
        self.rc = 0
        self.rollout = ""
        self.final = ""
        self.output_bytes = defaultdict(int)
        self.message_deltas = defaultdict(str)
        self.compaction_items = set()
        self.compacted = 0
        self.counted = 0
        self.children = set()
        self.usage_events = set()
        self.active_commands = set()
        self.command_exec_started = None
        self.tool_exec_sec = 0.0
        self.metrics = dict.fromkeys((
            "output_tokens", "compaction_count", "subagent_spawns", "approval_green",
            "approval_red", "approval_gray", "suppressed_output_bytes",
        ), 0)
        self.metrics.update(requested_tier=self.tier, resolved_tier="unknown", effort=self.effort)
        self.started = time.monotonic()

    def result(self, fallback=False):
        now = time.monotonic()
        elapsed = now - self.started
        tool_exec_sec = self.tool_exec_sec
        if self.command_exec_started is not None:
            tool_exec_sec += now - self.command_exec_started
        gen_sec = max(elapsed - tool_exec_sec, 0.001)
        self.metrics["tok_per_sec"] = round(self.metrics["output_tokens"] / gen_sec, 2)
        self.metrics["suppressed_output_bytes"] = sum(self.output_bytes.values())
        return {"status": self.rc, "session_id": self.sid, "final": self.final, "rollout": self.rollout,
                "metrics": self.metrics, "fallback": fallback, "duration_ms": round(elapsed * 1000)}

    async def run(self):
        resume = bool(self.sid)
        attached = False
        if resume:
            self.state = SessionState(self.config, self.sid, self.cwd)
        try:
            params = {
                "model": self.model, "cwd": self.cwd, "serviceTier": self.tier,
                "approvalPolicy": "never" if self.readonly else "on-request",
                # Codex 0.170.0 accepts one selector. Named profiles retain filesystem deny rules.
                "permissions": self.profile, "developerInstructions": instructions(self.readonly),
                "config": {"model_reasoning_effort": self.effort, **({"project_doc_max_bytes": 0} if self.readonly else {})},
            }
            if resume:
                params.update(threadId=self.sid, excludeTurns=True)
                if self.sid in self.rpc.routes:
                    self.rc = 74
                    return self.result()
            before = time.monotonic()
            response = await self.rpc.call("thread/resume" if resume else "thread/start", params)
            self.metrics["spawn_ms"] = round((time.monotonic() - before) * 1000, 3)
            self.metrics["resolved_tier"] = resolved_tier(response.get("serviceTier"))
            thread = response["thread"]
            if Path(thread.get("cwd", self.cwd)).resolve() != Path(self.cwd) or (resume and self.sid != thread["id"]):
                raise ValueError("Codex thread does not match the requested workspace or session")
            self.sid = thread["id"]
            self.rollout = thread.get("path") or ""
            if self.sid in self.rpc.routes:
                self.rc = 74
                return self.result()
            self.rpc.routes[self.sid] = self.queue
            attached = True
            self.state = self.state or SessionState(self.config, self.sid, self.cwd)
            self.rc = self.state.begin(self.role, resume)
            self.metrics["compaction_count"] = self.state.data.get("compaction_count", 0)
            if self.rc:
                return self.result()
            params = {
                "threadId": self.sid, "input": [{"type": "text", "text": self.prompt}],
                "effort": self.effort, "serviceTier": self.tier,
            }
            if self.schema is not None:
                params["outputSchema"] = self.schema
            self.turn_sent = True
            response = await self.rpc.call("turn/start", params)
            self.turn_id = response["turn"]["id"]
            await self.events()
            if self.pending_approval is not None:
                await self.interrupt()
                if self.terminal:
                    self.state.escalate(self.pending_approval)
                else:
                    self.rc = 75
            return self.result()
        except (OSError, RpcError, TimeoutError, KeyError):
            self.rc = 75 if self.turn_sent else 69
            return self.result(fallback=not self.turn_sent)
        finally:
            if self.turn_sent and not self.terminal and not self.interrupt_finished:
                await self.interrupt()
            if attached:
                self.rpc.routes.pop(self.sid, None)
                with suppress(RpcError, TimeoutError, OSError):
                    await self.rpc.call("thread/unsubscribe", {"threadId": self.sid}, timeout=2)

    async def events(self):
        wall = float(os.environ.get("CODEX_MAX_WALL_SEC", "900"))
        idle = float(os.environ.get("CODEX_IDLE_TIMEOUT_SEC", "300"))
        while not self.terminal and not self.rc:
            remaining = wall - (time.monotonic() - self.started)
            if remaining <= 0:
                raise TimeoutError
            message = await asyncio.wait_for(self.queue.get(), min(remaining, idle))
            if message is None:
                raise RpcError("Codex app-server disconnected during a turn")
            self.handle(message)

    async def interrupt(self):
        try:
            # The turn can complete after the decline and before the interrupt request is processed.
            with suppress(RpcError, TimeoutError):
                await self.rpc.call("turn/interrupt", {"threadId": self.sid, "turnId": self.turn_id}, timeout=5)
            async with asyncio.timeout(5):
                while not self.terminal:
                    message = await self.queue.get()
                    if message is None:
                        break
                    if "id" in message:
                        self.rpc.respond(message)
                    elif message.get("method") == "turn/completed":
                        turn = message["params"]["turn"]
                        self.terminal = turn["id"] == self.turn_id
        except (TimeoutError, OSError):
            await self.rpc.close()
        self.interrupt_finished = True

    def handle(self, message):
        method = message["method"]
        params = message.get("params") or {}
        if params.get("turnId") not in (None, self.turn_id):
            if "id" in message:
                self.rpc.respond(message)
            return
        if "id" in message:
            self.approval(message, params)
        elif method in OUTPUT_EVENTS:
            output = params.get("delta") or params.get("chunk") or ""
            self.output_bytes[params.get("itemId") or params.get("processId")] += len(output.encode())
        elif method == "item/agentMessage/delta":
            self.message_deltas[params.get("itemId")] += params.get("delta") or ""
        elif method == "thread/tokenUsage/updated":
            usage = params["tokenUsage"]
            total = usage.get("total", {}).get("totalTokens")
            if total not in self.usage_events:
                self.usage_events.add(total)
                self.metrics["output_tokens"] += usage.get("last", {}).get("outputTokens", 0)
        elif method in ("item/started", "item/completed"):
            self.item(params["item"], method == "item/completed")
        elif method == "thread/compacted":
            self.compacted += 1
            self.check_compactions()
        elif method == "turn/completed":
            turn = params["turn"]
            if turn["id"] != self.turn_id:
                return
            self.terminal = True
            for item in turn.get("items", []):
                self.item(item, True)
            if not self.rc and turn["status"] != "completed":
                self.rc = 1
        elif method == "thread/started":
            self.rollout = params.get("thread", {}).get("path") or self.rollout

    def item(self, item, completed):
        kind, item_id = item.get("type"), item.get("id")
        if kind in ("contextCompaction", "ContextCompaction"):
            self.compaction_items.add(item_id)
            self.check_compactions()
        elif kind == "agentMessage" and completed:
            if item.get("phase") != "commentary":
                self.final = item.get("text") or self.message_deltas.get(item_id, "")
        elif kind == "commandExecution":
            if completed:
                self.active_commands.discard(item_id)
                if not self.active_commands and self.command_exec_started is not None:
                    self.tool_exec_sec += time.monotonic() - self.command_exec_started
                    self.command_exec_started = None
                size = len((item.get("aggregatedOutput") or "").encode())
                self.output_bytes[item_id] = max(self.output_bytes[item_id], size)
            elif item_id is not None:
                if self.command_exec_started is None:
                    self.command_exec_started = time.monotonic()
                self.active_commands.add(item_id)
        elif kind == "collabAgentToolCall" and item.get("tool") == "spawnAgent":
            self.children.update(item.get("receiverThreadIds") or [])
            self.metrics["subagent_spawns"] = len(self.children)

    def check_compactions(self):
        seen = max(len(self.compaction_items), self.compacted)
        while seen > self.counted and not self.rc:
            self.counted += 1
            self.rc = self.state.compact(self.role)
            self.metrics["compaction_count"] = self.state.data["compaction_count"]

    def approval(self, message, params):
        method = message["method"]
        if method not in APPROVAL_METHODS:
            self.metrics["approval_red"] += 1
            self.rpc.respond(message)
            return
        op = operation(method, params, self.cwd)
        tier = self.policy.classify(op)
        if tier == "gray":
            grant = self.state.take_grant(op)
            if grant:
                tier = "green" if grant == "approve" else "red"
            else:
                self.pending_approval = op
                self.rc = 73
        self.metrics["approval_" + tier] += 1
        self.rpc.respond(message, tier == "green")
