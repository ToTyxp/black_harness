#!/usr/bin/env python3
"""Multiplex a single newline-delimited Codex app-server connection."""

import asyncio
from contextlib import suppress
import itertools
import json

from bbx_pool_home import child_environment, codex_flags
from bbx_pool_policy import APPROVAL_METHODS, PERMISSIONS, approval_response

MESSAGE_LIMIT = 16 * 1024 * 1024
RPC_TIMEOUT = 20


class RpcError(Exception):
    pass


class AppServer:
    def __init__(self):
        self.process = None
        self.reader = None
        self.waiting = {}
        self.routes = {}
        self.ids = itertools.count(1)

    async def start(self, executable, home):
        self.process = await asyncio.create_subprocess_exec(
            executable, "--no-daemon", "app-server", "--stdio", *codex_flags(home),
            cwd=home, env=child_environment(home),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, limit=MESSAGE_LIMIT,
        )
        self.reader = asyncio.create_task(self.read_messages())
        await self.call("initialize", {
            "clientInfo": {"name": "bbx-pool", "version": "7.1"},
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
            for queue in self.routes.values():
                queue.put_nowait(None)

    def dispatch(self, message):
        method = message.get("method")
        if method is None:
            future = self.waiting.get(message.get("id"))
            if future and not future.done():
                if "error" in message:
                    future.set_exception(RpcError("Codex app-server rejected RPC"))
                else:
                    future.set_result(message.get("result") or {})
            return
        params = message.get("params") or {}
        queue = self.routes.get(params.get("threadId") or params.get("conversationId"))
        if queue is not None:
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
        if self.reader:
            await self.reader
