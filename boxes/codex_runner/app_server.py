"""Multiplex Codex JSON-RPC over one app-server subprocess."""

import asyncio
from collections import deque
from itertools import count
import logging
from pathlib import Path
import time

from contracts.primitives.text_budget import clip_utf8

from ._app_hold import hold, publish, reap
from ._defaults import APP_RPC_TIMEOUT_SEC, PROCESS_SHUTDOWN_TIMEOUT_SEC
from ._diagnostics import drain_stderr
from ._frames import PARENT_KEYS, SPAWN_KEYS, frames
from .home import child_environment
from .wire import APPROVAL_METHODS, MESSAGE_LIMIT, approval_payload, encode


class RpcError(ConnectionError):
    pass


class RpcOversized(RpcError):
    """The response envelope is valid but the result is unavailable."""


class RpcRejected(RpcError):
    def __init__(self, error: object) -> None:
        self.error = error
        super().__init__(clip_utf8(str(error), 500))


def thread_id(params: dict) -> str | None:
    thread = params.get("thread")
    sid = params.get("threadId") or params.get("conversationId")
    if not sid and isinstance(thread, dict):
        sid = thread.get("id")
    return sid if isinstance(sid, str) else None


def parent_id(params: dict) -> str | None:
    thread = params.get("thread")
    if not isinstance(thread, dict):
        return None
    for key in PARENT_KEYS:
        if isinstance(parent := thread.get(key), str) and parent:
            return parent
    source = thread.get("source")
    subagent = source.get("subAgent") if isinstance(source, dict) else None
    if not isinstance(subagent, dict):
        return None
    spawn = subagent.get(SPAWN_KEYS[0]) or subagent.get(SPAWN_KEYS[1])
    if not isinstance(spawn, dict):
        return None
    parent = spawn.get(PARENT_KEYS[1]) or spawn.get(PARENT_KEYS[0])
    return parent if isinstance(parent, str) else None


def turn_id(params: dict) -> str | None:
    turn = params.get("turn")
    value = turn.get("id") if isinstance(turn, dict) else params.get("turnId")
    return value if isinstance(value, str) and value else None


TERMINAL = ("completed", "failed", "interrupted", "turn_aborted")


def _covers_dispatches(exclusions: list[frozenset[str]], terminals: list[str]) -> bool:
    """Find a distinct eligible terminal for every dispatch by augmenting paths."""
    if len(terminals) < len(exclusions):
        return False
    owner = {}

    def augment(start: int) -> bool:
        queue = deque([(start, None)])
        previous = {}
        while queue:
            index, incoming = queue.popleft()
            for tid in terminals:
                if tid in exclusions[index] or tid in previous:
                    continue
                previous[tid] = index, incoming
                if tid in owner:
                    queue.append((owner[tid], tid))
                    continue
                # Walk back from the free terminal, moving each prior match.
                free = tid
                while free is not None:
                    dispatch, incoming = previous[free]
                    owner[free] = dispatch
                    free = incoming
                return True
        return False

    return all(augment(start) for start in range(len(exclusions)))


class TurnRoute:
    def __init__(self) -> None:
        self.queue = asyncio.Queue()
        self.active = set()
        self.completed = set()
        self.completion = asyncio.Event()
        self.children = set()
        self.spawned = set()
        self.exclusions: dict[str, list[frozenset[str]]] = {}
        self.dispatches = set()
        self.pending = set()
        self.detaching = False
        self.revision = 0

    def dispatched(self, sid: str, sender: str, item: dict) -> None:
        # Both item notifications describe one dispatch. A turn already running
        # at dispatch cannot discharge the new input when it finishes.
        if isinstance(item_id := item.get("id"), str) and item_id:
            key = sid, sender, item_id
            if key in self.dispatches:
                return
            self.dispatches.add(key)
        if item["tool"] == "spawnAgent":
            # rootTurnId can route the initial turn before the spawn item.
            self.spawned.add(sid)
            excluded = frozenset()
        else:
            excluded = frozenset(tid for thread, tid in self.active | self.completed if thread == sid)
        self.exclusions.setdefault(sid, []).append(excluded)
        self.pending.add(sid)
        self._rematch(sid)
        self.revision += 1
        self.completion.set()

    def _rematch(self, sid: str) -> None:
        if sid in self.pending:
            terminals = sorted(tid for thread, tid in self.completed if thread == sid)
            if _covers_dispatches(self.exclusions[sid], terminals):
                self.pending.remove(sid)

    def finished(self, sid: str, tid: str) -> None:
        pair = sid, tid
        if pair in self.completed:
            return
        self.active.discard(pair)
        self.completed.add(pair)
        self._rematch(sid)
        self.completion.set()

    def started(self, sid: str, turn: str | None) -> None:
        pair = (sid, turn)
        if turn is not None and pair not in self.completed and pair not in self.active:
            self.active.add(pair)
            self.revision += 1


class AppServer:
    def __init__(self) -> None:
        self.process = None
        self.reader = None
        self.stderr_task = None
        self.waiting = {}
        self.routes = {}
        self.roots = {}
        self.config = None
        self.instance = None
        self.ids = count(1)

    def replacement(self):
        return AppServer()

    async def start(self, codex: str, home: Path, proxy: dict[str, str]) -> None:
        deadline = time.monotonic() + 2 * PROCESS_SHUTDOWN_TIMEOUT_SEC
        with hold(self.config, deadline) as fd:
            (self.config / "app-server.json").unlink(missing_ok=True)
            self.process = await asyncio.create_subprocess_exec(
                codex, "--no-daemon", "app-server", "--stdio",
                start_new_session=True, pass_fds=(fd,),
                cwd=home, env=child_environment(home, proxy), stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, limit=MESSAGE_LIMIT - 1,
            )
        self.stderr_task = asyncio.create_task(drain_stderr(
            self.process.stderr, self.config / "app-server.stderr.log",
        ))
        try:
            publish(self.config, self.instance, self.process.pid)
        except OSError:
            self.process.stdin.close()
            raise
        self.reader = asyncio.create_task(self.read())
        await self.call("initialize", {
            "clientInfo": {"name": "bbx-runner", "version": "10.0.0"},
            "capabilities": {"experimentalApi": True},
        })
        self.send({"method": "initialized"})

    def send(self, msg: dict) -> None:
        if self.process is None:
            raise RpcError("Codex app-server is unavailable")
        if self.process.stdin.is_closing():
            self.reader.cancel()
            raise RpcError("Codex app-server input stream is closed")
        self.process.stdin.write(encode(msg))

    async def drain(self) -> None:
        try:
            await self.process.stdin.drain()
        except OSError:
            self.reader.cancel()
            raise

    async def call(self, method: str, params: dict, timeout: float | None = APP_RPC_TIMEOUT_SEC) -> dict:
        if self.reader is None or self.reader.done():
            raise RpcError("Codex app-server is unavailable")
        request_id = next(self.ids)
        future = asyncio.get_running_loop().create_future()
        self.waiting[request_id] = (future, params["threadId"] if method == "turn/start" else None)
        try:
            async with asyncio.timeout(timeout):
                self.send({"id": request_id, "method": method, "params": params})
                await self.drain()
                return await future
        finally:
            self.waiting.pop(request_id, None)
            if future.done() and not future.cancelled():
                future.exception()

    def respond(self, message: dict, result: dict | None = None) -> None:
        method = message["method"]
        response = {"id": message["id"]}
        if method in APPROVAL_METHODS:
            response["result"] = result if result is not None else approval_payload(method, {})
        else:
            response["error"] = {"code": -32601, "message": "Unsupported app-server request"}
        self.send(response)

    def _response(self, request_id, message: dict) -> None:
        pending = self.waiting.get(request_id) if type(request_id) is int else None
        if pending is None:
            return
        future, sid = pending
        if future.done():
            return
        result = message.get("result")
        if "error" in message:
            if "result" in message or message["error"] is None:
                future.set_exception(RpcError("Ambiguous RPC response"))
            else:
                future.set_exception(RpcRejected(message["error"]))
            return
        if isinstance(result, dict) and sid is not None and (route := self.routes.get(sid)) is not None:
            # Even a projected result can identify a start that detach must interrupt.
            self._started(route, sid, turn_id(result))
        if message.get("_oversized"):
            future.set_exception(RpcOversized("Oversized app-server response"))
        elif isinstance(result, dict):
            future.set_result(result)
        else:
            future.set_exception(RpcError("Invalid RPC result"))

    def dispatch(self, message: dict) -> None:
        method, request_id = message.get("method"), message.get("id")
        if method is None:
            self._response(request_id, message)
            return
        if not isinstance(method, str):
            return
        params = message.get("params")
        sid = thread_id(params) if isinstance(params, dict) else None
        if sid:
            self._notify(sid, method, params, message)
        elif "id" in message:
            self.respond(message)

    def _started(self, route, sid, tid):
        if tid and sid not in route.children:
            self.roots[tid] = route
        route.started(sid, tid)
        route.completion.set()

    def _route_item(self, route, sid, item):
        kind = item.get("type")
        if kind == "subAgentActivity":
            receivers = [item.get("agentThreadId")]
        elif kind == "collabAgentToolCall":
            receivers = item.get("receiverThreadIds")
        else:
            return
        if isinstance(receivers, list):
            for child in receivers:
                if isinstance(child, str) and child and child != sid:
                    self.route_child(child, route)
                    if item.get("tool") in ("spawnAgent", "sendInput") and child in route.children:
                        route.dispatched(child, sid, item)

    def _notify(self, sid, method, params, message):
        if "id" in message and method not in APPROVAL_METHODS:
            self.respond(message)
            return
        if "id" in message and message.get("_oversized"):
            self.respond(message)
            # Queue only the denial for ordered accounting. Detach must never reply twice.
            message = dict(message)
            del message["id"]
        turn = params.get("turn")
        if isinstance(turn, dict) and isinstance(root := turn.get("rootTurnId"), str):
            if owner := self.roots.get(root):
                self.route_child(sid, owner)
        if sid and method == "thread/started":
            parent = parent_id(params)
            if sid != parent and (owner := self.routes.get(parent)) is not None:
                self.route_child(sid, owner)
        route = self.routes.get(sid)
        if route is not None:
            item = params.get("item")
            if method in ("item/started", "item/completed") and isinstance(item, dict):
                self._route_item(route, sid, item)
            if method == "turn/started":
                self._started(route, sid, turn_id(params))
            elif (method == "turn/completed" and isinstance(turn, dict)
                  and turn.get("status") in TERMINAL and (completed := turn_id(params))):
                route.finished(sid, completed)
            if not route.detaching:
                route.queue.put_nowait(message)
            elif "id" in message:
                self.respond(message)
        elif "id" in message:
            self.respond(message)

    def route_child(self, sid: str, route: TurnRoute) -> None:
        if sid not in self.routes:
            self.routes[sid] = route
            route.children.add(sid)
            route.completion.set()

    async def read(self) -> None:
        try:
            async for message in frames(self.process.stdout):
                self.dispatch(message)
        except (OSError, ValueError, asyncio.IncompleteReadError) as exc:
            logging.warning("App-server stream closed: %s", exc)
        finally:
            for future, _ in self.waiting.values():
                if not future.done():
                    future.set_exception(RpcError("Codex app-server closed its stream"))
            for route in set(self.routes.values()):
                route.queue.put_nowait(None)

    async def close(self) -> bool:
        if self.process is not None and self.config:
            deadline = time.monotonic() + 2 * PROCESS_SHUTDOWN_TIMEOUT_SEC
            if not await asyncio.to_thread(reap, self.config, deadline, self.instance):
                return False
            try:
                await asyncio.wait_for(self.process.wait(), PROCESS_SHUTDOWN_TIMEOUT_SEC)
            except TimeoutError:
                return False
        if self.stderr_task is not None:
            try:
                await asyncio.wait_for(self.stderr_task, PROCESS_SHUTDOWN_TIMEOUT_SEC)
            except TimeoutError:
                logging.warning("App-server stderr did not close")
        if self.reader is not None:
            self.reader.cancel()
            await asyncio.gather(self.reader, return_exceptions=True)
        return True
