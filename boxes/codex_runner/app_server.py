"""Multiplex Codex JSON-RPC over one app-server subprocess."""

import asyncio
from contextlib import suppress
from itertools import count
from pathlib import Path

from .home import child_environment
from .wire import APPROVAL_METHODS, MESSAGE_LIMIT, approval_payload, decode, encode


class RpcError(ConnectionError):
    pass


def thread_id(params: dict) -> str | None:
    thread = params.get("thread")
    sid = params.get("threadId") or params.get("conversationId")
    if not sid and isinstance(thread, dict):
        sid = thread.get("id")
    return sid if isinstance(sid, str) else None


def parent_id(params: dict) -> str | None:
    thread = params.get("thread")
    source = thread.get("source") if isinstance(thread, dict) else None
    subagent = source.get("subAgent") if isinstance(source, dict) else None
    spawn = subagent.get("thread_spawn") or subagent.get("threadSpawn") if isinstance(subagent, dict) else None
    parent = spawn.get("parent_thread_id") or spawn.get("parentThreadId") if isinstance(spawn, dict) else None
    return parent if isinstance(parent, str) else None


class AppServer:
    def __init__(self) -> None:
        self.process = None
        self.reader = None
        self.waiting = {}
        self.routes = {}
        self.ids = count(1)

    async def start(self, codex: str, home: Path, proxy: dict[str, str]) -> None:
        self.process = await asyncio.create_subprocess_exec(
            codex, "--no-daemon", "app-server", "--stdio",
            "--disable", "system_proxy_fallback", "--disable", "plugins",
            "--disable", "remote_plugin", "--disable", "apps",
            cwd=home, env=child_environment(home, proxy), stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, limit=MESSAGE_LIMIT,
        )
        self.reader = asyncio.create_task(self.read())
        await self.call("initialize", {
            "clientInfo": {"name": "bbx-runner", "version": "10.0.0"},
            "capabilities": {"experimentalApi": True},
        })
        self.send({"method": "initialized"})

    def send(self, msg: dict) -> None:
        if self.process is None or self.process.stdin.is_closing():
            raise RpcError("Codex app-server is unavailable")
        self.process.stdin.write(encode(msg))

    async def call(self, method: str, params: dict, timeout: float = 20.0) -> dict:
        if self.reader is None or self.reader.done():
            raise RpcError("Codex app-server is unavailable")
        request_id = next(self.ids)
        future = asyncio.get_running_loop().create_future()
        self.waiting[request_id] = future
        try:
            self.send({"id": request_id, "method": method, "params": params})
            return await asyncio.wait_for(future, timeout)
        finally:
            self.waiting.pop(request_id, None)

    def respond(self, message: dict, result: dict | None = None) -> None:
        method = message["method"]
        response = {"id": message["id"]}
        if method in APPROVAL_METHODS:
            response["result"] = result if result is not None else approval_payload(method, {})
        else:
            response["error"] = {"code": -32601, "message": "Unsupported app-server request"}
        self.send(response)

    def dispatch(self, message: dict) -> None:
        method, request_id = message.get("method"), message.get("id")
        if method is None:
            future = self.waiting.get(request_id) if type(request_id) is int else None
            if future and not future.done():
                result = message.get("result")
                if "error" in message or not isinstance(result, dict):
                    future.set_exception(RpcError(str(message.get("error", "Invalid RPC result"))[:500]))
                else:
                    future.set_result(result)
            return
        if not isinstance(method, str):
            return
        params = message.get("params")
        sid = thread_id(params) if isinstance(params, dict) else None
        if sid and method == "thread/started":
            if owner := self.routes.get(parent_id(params)):
                self.routes.setdefault(sid, owner)
        queue = self.routes.get(sid)
        if queue is not None:
            item = params.get("item")
            if method in ("item/started", "item/completed") and isinstance(item, dict):
                if item.get("type") == "collabAgentToolCall" and item.get("tool") == "spawnAgent":
                    receivers = item.get("receiverThreadIds")
                    if isinstance(receivers, list):
                        for child in receivers:
                            if isinstance(child, str) and child:
                                self.routes.setdefault(child, queue)
            queue.put_nowait(message)
        elif "id" in message:
            self.respond(message)

    async def read(self) -> None:
        try:
            while line := await self.process.stdout.readline():
                self.dispatch(decode(line))
        except (OSError, ValueError):
            pass
        finally:
            for future in self.waiting.values():
                if not future.done():
                    future.set_exception(RpcError("Codex app-server closed its stream"))
            for queue in set(self.routes.values()):
                queue.put_nowait(None)

    async def close(self) -> None:
        if self.process is not None and self.process.returncode is None:
            with suppress(ProcessLookupError):
                self.process.terminate()
            try:
                await asyncio.wait_for(self.process.wait(), 3)
            except TimeoutError:
                with suppress(ProcessLookupError):
                    self.process.kill()
                with suppress(TimeoutError):
                    await asyncio.wait_for(self.process.wait(), 3)
        if self.reader is not None:
            self.reader.cancel()
            await asyncio.gather(self.reader, return_exceptions=True)
