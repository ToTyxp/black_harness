"""One routed app-server turn and its in-memory telemetry."""

import asyncio
from contextlib import suppress
from pathlib import Path
import time

from .app_server import AppServer, RpcError, thread_id
from .wire import APPROVAL_METHODS


DEFAULT_NEUTRAL_WORKER_INSTRUCTIONS = "Follow the task instructions and report the outcome accurately."


def _usage_counts(values: dict) -> tuple[int, int, int]:
    return tuple(
        value if type(value := values.get(key)) is int and value >= 0 else 0
        for key in ("inputTokens", "cachedInputTokens", "outputTokens")
    )


class TurnUsage:
    def __init__(self) -> None:
        self.input_tokens = self.cached_input_tokens = self.output_tokens = 0
        self.started = time.monotonic()
        self.last_updated = 0.0
        self.totals = {}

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

    def snapshot(self) -> dict:
        return {
            "input_tokens": self.input_tokens,
            "cached_input_tokens": self.cached_input_tokens,
            "output_tokens": self.output_tokens,
            "tok_per_sec": (
                round(self.output_tokens / max(time.monotonic() - self.started, 0.001), 3)
                if self.last_updated else None
            ),
            "cache_hit_rate": (
                self.cached_input_tokens / self.input_tokens if self.input_tokens else None
            ),
        }


def _thread_params(request: dict) -> dict:
    role = request["tier"]
    is_sol = role == "sol"
    effort = request["effort"] or ("xhigh" if is_sol else "max" if role == "astra" else "medium")
    config = {"model_reasoning_effort": effort}
    readonly = request["sandbox"] == "readonly"
    if readonly:
        config.update(project_doc_max_bytes=0, features={"multi_agent": False})
    return {
        "cwd": request["cwd"], "approvalPolicy": "on-request",
        "permissions": "bbx_readonly" if readonly else "bbx_workspace",
        "developerInstructions": request["instructions"] or DEFAULT_NEUTRAL_WORKER_INSTRUCTIONS,
        "model": request["model"], "serviceTier": "ultrafast" if is_sol else "fast",
        "config": config,
    }


class Turn:
    def __init__(self, rpc: AppServer, request: dict, approve, stop_pool) -> None:
        self.rpc = rpc
        self.request = request
        self.approve = approve
        self.stop_pool = stop_pool
        self.queue = asyncio.Queue()
        self.sid = request["session_id"]
        self.turn_id = None
        self.started = False
        self.terminal = False
        self.usage = TurnUsage()
        self.deltas = {}
        self.final = ""

    def snapshot(self) -> dict:
        return {"session_id": self.sid, "turn_id": self.turn_id, **self.usage.snapshot()}

    def result(self, status: int, reason: str = "", detail: str = "") -> dict:
        return {
            "status": status, "reason": reason, "detail": detail, "session_id": self.sid,
            "final": self.final, "metrics": self.usage.snapshot(),
        }

    async def run(self) -> dict:
        if self.sid and self.rpc.routes.setdefault(self.sid, self.queue) is not self.queue:
            return self.result(74, "session_busy")
        try:
            thread_params = _thread_params(self.request)
            await self.open_thread(thread_params)
            params = {
                "threadId": self.sid, "input": [{"type": "text", "text": self.request["prompt"]}],
                "effort": thread_params["config"]["model_reasoning_effort"],
                "serviceTier": thread_params["serviceTier"],
            }
            if self.request["output_schema"] is not None:
                params["outputSchema"] = self.request["output_schema"]
            self.usage.started = time.monotonic()
            self.started = True
            response = await self.rpc.call("turn/start", params)
            self.turn_id = response["turn"]["id"]
            if not isinstance(self.turn_id, str) or not self.turn_id:
                raise RpcError("Codex app-server returned an invalid turn ID")
            return await self.events()
        except (OSError, TimeoutError) as exc:
            return self.result(75, "app_server_error", str(exc) or "Codex RPC timed out")
        except (KeyError, TypeError, ValueError) as exc:
            return self.result(75, "app_server_protocol_error", str(exc))
        finally:
            await self.detach()

    async def open_thread(self, params: dict) -> None:
        method = "thread/start"
        if self.sid:
            method = "thread/resume"
            params.update(threadId=self.sid, excludeTurns=True)
        response = await self.rpc.call(method, params)
        thread = response["thread"]
        sid = thread["id"]
        if not isinstance(sid, str) or not sid or (self.sid and self.sid != sid):
            raise RpcError("Codex returned an unexpected session ID")
        if Path(thread.get("cwd", self.request["cwd"])).resolve() != Path(self.request["cwd"]):
            raise RpcError("Codex thread does not match the requested working directory")
        if self.rpc.routes.setdefault(sid, self.queue) is not self.queue:
            raise RpcError("Codex returned a session that is already running")
        self.sid = sid

    async def events(self) -> dict:
        while (message := await self.queue.get()) is not None:
            method, params = message["method"], message["params"]
            sid = thread_id(params)
            matches = sid == self.sid and params.get("turnId") in (None, self.turn_id)
            if "id" in message:
                if (matches or sid != self.sid) and method in APPROVAL_METHODS:
                    self.rpc.respond(message, await self.approve(method, params))
                else:
                    self.rpc.respond(message)
            elif method == "thread/tokenUsage/updated" and (matches or sid != self.sid):
                if isinstance(usage := params.get("tokenUsage"), dict):
                    self.usage.update(sid, usage)
            elif matches and method == "item/agentMessage/delta":
                item_id, delta = params.get("itemId"), params.get("delta")
                if isinstance(item_id, str) and isinstance(delta, str):
                    self.deltas.setdefault(item_id, []).append(delta)
            elif matches and method == "item/completed":
                self.record_message(params.get("item"))
            elif matches and method == "turn/completed":
                completed = params.get("turn")
                if isinstance(completed, dict) and completed.get("id") == self.turn_id:
                    return self.complete(completed)
        raise RpcError("Codex app-server closed its stream")

    def record_message(self, item) -> None:
        if not isinstance(item, dict) or item.get("type") != "agentMessage" or item.get("phase") == "commentary":
            return
        text, item_id = item.get("text"), item.get("id")
        if isinstance(text, str) and text:
            self.final = text
        elif isinstance(item_id, str) and item_id in self.deltas:
            self.final = "".join(self.deltas[item_id])

    def complete(self, turn: dict) -> dict:
        self.terminal = True
        items = turn.get("items")
        if isinstance(items, list):
            for item in items:
                self.record_message(item)
        if turn.get("status") != "completed":
            return self.result(1, "turn_failed", str(turn.get("error") or turn.get("status"))[:500])
        return self.result(0)

    async def detach(self) -> None:
        threads = [sid for sid, queue in self.rpc.routes.items() if queue is self.queue]
        for sid in threads:
            del self.rpc.routes[sid]
        while not self.queue.empty():
            message = self.queue.get_nowait()
            if message and "id" in message:
                with suppress(OSError, ValueError):
                    self.rpc.respond(message)
        if self.started and not self.terminal:
            try:
                if not isinstance(self.turn_id, str):
                    raise RpcError("Unconfirmed turn ID")
                await self.rpc.call("turn/interrupt", {"threadId": self.sid, "turnId": self.turn_id}, timeout=2)
            except (OSError, TimeoutError):
                self.stop_pool()
        for sid in threads:
            with suppress(OSError, TimeoutError):
                await self.rpc.call("thread/unsubscribe", {"threadId": sid}, timeout=2)
