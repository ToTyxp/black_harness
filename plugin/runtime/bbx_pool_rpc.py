#!/usr/bin/env python3
"""Multiplex a single newline-delimited Codex app-server connection."""

import asyncio
from contextlib import suppress
import itertools
import json
from pathlib import Path
import stat

from bbx_pool_home import child_environment, codex_flags, read_json, write_private
from guards.pool_approval import APPROVAL_METHODS, PERMISSIONS, approval_response

MESSAGE_LIMIT = 16 * 1024 * 1024
RPC_TIMEOUT = 20
STDERR_LIMIT = 256 * 1024
STDERR_LOG = "pool-stderr.log"
SUMMARY_LIMIT = 300


class RpcError(Exception):
    pass


class RpcRejected(RpcError):
    """An error response explicitly rejected this request."""


def message_thread(params):
    return params.get("threadId") or params.get("conversationId") or (params.get("thread") or {}).get("id")


def spawn_parent(params):
    source = (params.get("thread") or {}).get("source")
    subagent = source.get("subAgent") if isinstance(source, dict) else None
    if isinstance(subagent, dict):
        spawn = subagent.get("thread_spawn") or subagent.get("threadSpawn")
        if isinstance(spawn, dict):
            return spawn.get("parent_thread_id") or spawn.get("parentThreadId")
    return None


def spawn_receivers(item):
    if item.get("type") == "collabAgentToolCall" and item.get("tool") == "spawnAgent":
        receivers = item.get("receiverThreadIds")
        if isinstance(receivers, list):
            return [sid for sid in receivers if isinstance(sid, str) and sid]
    return ()


def error_summary(error, *, include_info=False):
    def text(value):
        if value is None:
            return ""
        return " ".join(str(value)[:SUMMARY_LIMIT].split()).encode("utf-8", "replace").decode()

    if not isinstance(error, dict):
        return text(error) or (type(error).__name__ if isinstance(error, Exception) else "")
    code = text(error.get("code"))
    message = text(error.get("message"))
    info = text(error.get("codexErrorInfo"))[:SUMMARY_LIMIT // 3] if include_info else ""
    summary = ": ".join(part for part in (code, message) if part)
    if info and summary:
        return f"{summary[:SUMMARY_LIMIT - len(info) - 3]} | {info}"
    return (summary or info)[:SUMMARY_LIMIT]


def write_stderr_log(config, error, stderr=""):
    if config.is_symlink():
        return
    path = config / STDERR_LOG
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            return
    except FileNotFoundError:
        pass
    header = (error_summary(error) + "\n").encode()
    tail = stderr[-STDERR_LIMIT:].encode("utf-8", "replace")
    tail = tail[-(STDERR_LIMIT - len(header)):].decode("utf-8", "ignore").encode()
    write_private(path, header + tail)


class AppServer:
    def __init__(self):
        self.process = None
        self.reader = None
        self.stderr_reader = None
        self._stderr = bytearray()
        self.waiting = {}
        self.routes = {}
        self.ids = itertools.count(1)

    async def start(self, executable, home):
        manifest = read_json(Path(__file__).resolve().parent.parent / "plugin.json")
        version = manifest.get("version") if isinstance(manifest, dict) else None
        if not isinstance(version, str) or not version:
            version = "9.0.0"
        self.process = await asyncio.create_subprocess_exec(
            executable, "--no-daemon", "app-server", "--stdio", *codex_flags(home),
            cwd=home, env=child_environment(home),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, limit=MESSAGE_LIMIT,
        )
        self.stderr_reader = asyncio.create_task(self.read_stderr())
        self.reader = asyncio.create_task(self.read_messages())
        await self.call("initialize", {
            "clientInfo": {"name": "bbx-pool", "version": version},
            "capabilities": {"experimentalApi": True},
        })
        self.send({"method": "initialized"})

    def send(self, message):
        self.process.stdin.write((json.dumps(message, ensure_ascii=False) + "\n").encode())

    async def call(self, method, params, timeout=RPC_TIMEOUT):
        if not self.process or self.process.returncode is not None or self.reader.done():
            raise RpcError("Codex app-server is unavailable")
        request_id = next(self.ids)
        future = asyncio.get_running_loop().create_future()
        self.waiting[request_id] = future
        try:
            self.send({"id": request_id, "method": method, "params": params})
            return await asyncio.wait_for(future, timeout)
        finally:
            self.waiting.pop(request_id, None)

    def respond(self, message, accepted=False):
        method = message["method"]
        response = {"id": message["id"]}
        if method == PERMISSIONS:
            permissions = (message.get("params") or {}).get("permissions") if accepted else None
            response["result"] = {"permissions": permissions or {}}
        elif method in APPROVAL_METHODS:
            response["result"] = approval_response(method, accepted)
        else:
            response["error"] = {"code": -32601, "message": "Unsupported BBX request"}
        self.send(response)

    async def read_messages(self):
        try:
            while line := await self.process.stdout.readline():
                message = json.loads(line)
                self.dispatch(message)
        except (OSError, ValueError):
            pass
        finally:
            for future in self.waiting.values():
                if not future.done():
                    future.set_exception(RpcError("Codex app-server closed its stream"))
            for queue in set(self.routes.values()):
                queue.put_nowait(None)

    async def read_stderr(self):
        with suppress(OSError):
            while chunk := await self.process.stderr.read(64 * 1024):
                del self._stderr[:max(0, len(self._stderr) + len(chunk) - STDERR_LIMIT)]
                self._stderr.extend(chunk)

    def stderr_tail(self):
        return self._stderr.decode("utf-8", "replace")

    def dispatch(self, message):
        method = message.get("method")
        if method is None:
            future = self.waiting.get(message.get("id"))
            if future and not future.done():
                if "error" in message:
                    detail = error_summary(message["error"])
                    future.set_exception(RpcRejected(detail or "Codex app-server rejected RPC"))
                else:
                    future.set_result(message.get("result") or {})
            return
        params = message.get("params") or {}
        sid = message_thread(params)
        if method == "thread/started" and sid:
            parent_queue = self.routes.get(spawn_parent(params))
            if parent_queue is not None:
                self.routes.setdefault(sid, parent_queue)
        queue = self.routes.get(sid)
        if queue is not None:
            if method in ("item/started", "item/completed"):
                for child in spawn_receivers(params.get("item") or {}):
                    self.routes.setdefault(child, queue)
            queue.put_nowait(message)
        elif "id" in message:
            self.respond(message)

    async def close(self):
        if self.process and self.process.returncode is None:
            with suppress(ProcessLookupError):
                self.process.terminate()
            try:
                await asyncio.wait_for(self.process.wait(), 3)
            except TimeoutError:
                with suppress(ProcessLookupError):
                    self.process.kill()
                await self.process.wait()
        readers = [task for task in (self.reader, self.stderr_reader) if task is not None]
        if readers:
            # A descendant may keep a copy of a pipe after the app-server exits.
            _, pending = await asyncio.wait(readers, timeout=3)
            for task in pending:
                task.cancel()
            await asyncio.gather(*readers, return_exceptions=True)
