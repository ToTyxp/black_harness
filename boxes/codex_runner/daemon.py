"""Detached Unix-socket broker for a single warm Codex app-server."""

import asyncio
from contextlib import suppress
from itertools import count
import os
from pathlib import Path
import secrets
import signal
import sys
import time

from .app_server import AppServer
from .home import prepare_home, proxy_digest, write_private
from .turn import Turn
from .wire import (
    MESSAGE_LIMIT, SOCKET_NAME, STATE, PoolProtocolError, approval_payload, decode, encode,
    new_socket_path, read_state, remove_socket,
)


class TurnConnection:
    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.reader = reader
        self.writer = writer
        self.ids = count(1)
        self.waiting = {}

    async def send(self, message: dict) -> None:
        self.writer.write(encode(message))
        await self.writer.drain()

    async def receive(self) -> None:
        try:
            while True:
                reply = decode(await self.reader.readline())
                approval_id = reply.get("approval_id")
                result = reply.get("result")
                future = self.waiting.get(approval_id) if type(approval_id) is int else None
                if future is not None and not future.done() and isinstance(result, dict):
                    future.set_result(result)
                elif not isinstance(result, dict):
                    raise PoolProtocolError("Invalid approval response")
        except (OSError, ValueError):
            pass

    async def approve(self, method: str, params: dict) -> dict:
        request_id = next(self.ids)
        future = asyncio.get_running_loop().create_future()
        self.waiting[request_id] = future
        try:
            await self.send({"approval_id": request_id, "method": method, "params": params})
            return await asyncio.wait_for(future, 60)
        except (OSError, TimeoutError, ValueError):
            return approval_payload(method, params)
        finally:
            self.waiting.pop(request_id, None)


class Pool:
    def __init__(self, config: Path, identity: dict, proxy: dict[str, str]) -> None:
        self.config = config
        self.identity = identity
        self.proxy = proxy
        self.app = AppServer()
        self.turns = set()
        self.recent = {}
        self.token = secrets.token_urlsafe(32)
        self.stopping = False
        self.changed = asyncio.Event()
        self.last_turn_finished = time.monotonic()

    def stop(self) -> None:
        self.stopping = True
        self.changed.set()

    def status(self) -> dict:
        live = [turn.snapshot() for turn in self.turns]
        latest = max(self.turns, key=lambda turn: turn.usage.last_updated, default=None)
        metrics = latest.usage.snapshot() if latest and latest.usage.last_updated else self.recent
        return {
            "running": True, "stopping": self.stopping, "pid": os.getpid(), **self.identity,
            "active_turns": len(live), "live_turns": live,
            "recent_tok_per_sec": metrics.get("tok_per_sec"), "cache_hit_rate": metrics.get("cache_hit_rate"),
        }

    async def session(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            request = decode(await asyncio.wait_for(reader.readline(), 5))
            token = request.get("token")
            if not isinstance(token, str) or not secrets.compare_digest(token.encode(), self.token.encode()):
                return
            action = request.get("action")
            connection = TurnConnection(reader, writer)
            if action in ("status", "stop"):
                if action == "stop":
                    self.stop()
                await connection.send(self.status())
            elif action == "run":
                await self.run_turn(request, connection)
        except (OSError, ValueError, KeyError, TypeError, TimeoutError):
            pass
        finally:
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()

    async def run_turn(self, request: dict, connection: TurnConnection) -> None:
        if self.stopping or request.get("identity") != self.identity:
            await connection.send({"status": 75, "reason": "pool_draining"})
            return
        turn = Turn(self.app, request["turn"], connection.approve, self.stop)
        self.turns.add(turn)
        task = asyncio.create_task(turn.run())
        replies = asyncio.create_task(connection.receive())
        try:
            await asyncio.wait((task, replies), return_when=asyncio.FIRST_COMPLETED)
            if task.done():
                result = task.result()
                if turn.usage.last_updated:
                    self.recent = result["metrics"]
                await connection.send(result)
        finally:
            for pending in (task, replies):
                if not pending.done():
                    pending.cancel()
            await asyncio.gather(task, replies, return_exceptions=True)
            self.turns.remove(turn)
            self.last_turn_finished = time.monotonic()
            self.changed.set()

    async def serve(self) -> None:
        state_path = self.config / STATE
        with suppress(OSError, ValueError, KeyError, TypeError):
            remove_socket(self.config, Path(read_state(self.config)["socket_path"]))
        state_path.unlink(missing_ok=True)
        with suppress(OSError):
            remove_socket(self.config, self.config / SOCKET_NAME)
        path = new_socket_path(self.config)
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, self.stop)
        try:
            home = prepare_home(self.config, self.proxy)
            await self.app.start(self.identity["codex"], home, self.proxy)
            async with await asyncio.start_unix_server(self.session, path, limit=MESSAGE_LIMIT):
                path.chmod(0o600)
                write_private(state_path, encode({"socket_path": str(path), "token": self.token}))
                while True:
                    idle = time.monotonic() - self.last_turn_finished
                    if not self.turns and (self.stopping or self.app.reader.done() or idle >= 1800):
                        break
                    self.changed.clear()
                    with suppress(TimeoutError):
                        await asyncio.wait_for(self.changed.wait(), 0.5)
        finally:
            await self.app.close()
            state_path.unlink(missing_ok=True)
            with suppress(OSError):
                remove_socket(self.config, path)


def main(args: list[str]) -> int:
    config, codex, snapshot_root, lock_fd = args
    try:
        proxy = decode(sys.stdin.buffer.readline(MESSAGE_LIMIT + 1))
        identity = {"codex": codex, "snapshot_root": snapshot_root, "proxy_digest": proxy_digest(proxy)}
        asyncio.run(Pool(Path(config), identity, proxy).serve())
    except (OSError, ValueError, TimeoutError) as exc:
        print(str(exc) or type(exc).__name__, file=sys.stderr)
        return 1
    finally:
        os.close(int(lock_fd))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
