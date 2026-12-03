"""Detached Unix-socket broker for a single warm Codex app-server."""

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager, suppress
from functools import partial
from itertools import count
import os
from pathlib import Path
import secrets
import signal
import sys
import time

from .app_server import AppServer
from .home import inherited_effort, prepare_home, proxy_digest, write_private
from .transport import SOCKET_NAME, new_socket_path, remove_socket
from .turn import Turn
from .wire import MESSAGE_LIMIT, STATE, PoolProtocolError, approval_payload, decode, encode, read_state


SessionHandler = Callable[[asyncio.StreamReader, asyncio.StreamWriter], Awaitable[None]]
PoolListener = Callable[[SessionHandler], AbstractAsyncContextManager[dict[str, str]]]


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
                    future.set_result((result, reply.get("accepted") is True))
                elif not isinstance(result, dict):
                    raise PoolProtocolError("Invalid approval response")
        except (OSError, ValueError):
            pass

    async def approve(self, method: str, params: dict) -> tuple[dict, bool]:
        request_id = next(self.ids)
        future = asyncio.get_running_loop().create_future()
        self.waiting[request_id] = future
        try:
            await self.send({"approval_id": request_id, "method": method, "params": params})
            return await future
        except (OSError, ValueError):
            return approval_payload(method, params), False
        finally:
            self.waiting.pop(request_id, None)


class Pool:
    def __init__(self, config: Path, identity: dict, proxy: dict[str, str], *, pid: int | None = None, denied_paths: tuple[str, ...] = ()) -> None:
        self.config = config
        self.identity = identity
        self.proxy = proxy
        self.pid = pid
        self.denied_paths = tuple(denied_paths)
        self.app = AppServer()
        self.default_effort = None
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
            "running": True, "stopping": self.stopping,
            "pid": self.app.process.pid if self.pid is None else self.pid, **self.identity,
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
        turn = Turn(self.app, request["turn"], connection.approve, self.stop, self.default_effort)
        self.turns.add(turn)
        task = asyncio.create_task(turn.run())
        replies = asyncio.create_task(connection.receive())
        result = None
        try:
            await asyncio.wait((task, replies), return_when=asyncio.FIRST_COMPLETED)
            if task.done():
                result = task.result()
                if turn.usage.last_updated:
                    self.recent = result["metrics"]
                if result["reason"] in ("turn_timeout", "turn_loop_breaker"):
                    # Cleanup has its own RPC budget after an early turn exit.
                    await connection.send(result)
                    result = None
        finally:
            for pending in (task, replies):
                if not pending.done():
                    pending.cancel()
            await asyncio.gather(task, replies, return_exceptions=True)
            try:
                await turn.detach()
            finally:
                self.turns.remove(turn)
                self.last_turn_finished = time.monotonic()
                self.changed.set()
        if result is not None:
            await connection.send(result)

    async def serve(self, listen: PoolListener) -> None:
        state_path = self.config / STATE
        try:
            home = prepare_home(self.config, self.proxy, self.denied_paths, codex_bin=self.identity.get("codex"))
            self.default_effort = inherited_effort(home)
            await self.app.start(self.identity["codex"], home, self.proxy)
            async with listen(self.session) as address:
                write_private(state_path, encode({**address, "token": self.token}))
                while True:
                    idle = time.monotonic() - self.last_turn_finished
                    if not self.turns and (self.stopping or self.app.reader.done() or idle >= 1800):
                        break
                    self.changed.clear()
                    with suppress(TimeoutError):
                        await asyncio.wait_for(self.changed.wait(), 0.5)
        finally:
            try:
                await self.app.close()
            finally:
                state_path.unlink(missing_ok=True)


@asynccontextmanager
async def _listen_unix(config: Path, session: SessionHandler):
    path = new_socket_path(config)
    try:
        async with await asyncio.start_unix_server(session, path, limit=MESSAGE_LIMIT):
            path.chmod(0o600)
            yield {"socket_path": str(path)}
    finally:
        with suppress(OSError):
            remove_socket(config, path)


async def _serve_unix(pool: Pool) -> None:
    config = pool.config
    with suppress(OSError, ValueError, KeyError, TypeError):
        remove_socket(config, Path(read_state(config)["socket_path"]))
    (config / STATE).unlink(missing_ok=True)
    with suppress(OSError):
        remove_socket(config, config / SOCKET_NAME)
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, pool.stop)
    await pool.serve(partial(_listen_unix, config))


def main(args: list[str]) -> int:
    config, codex, snapshot_root, lock_fd = args
    try:
        boot = decode(sys.stdin.buffer.readline(MESSAGE_LIMIT + 1))
        if isinstance(boot.get("proxy"), dict):
            proxy = boot["proxy"]
            denied_paths = tuple(str(p) for p in (boot.get("denied_paths") or ()) if isinstance(p, str))
        else:
            proxy = boot
            denied_paths = ()
        identity = {"codex": codex, "snapshot_root": snapshot_root, "proxy_digest": proxy_digest(proxy)}
        asyncio.run(_serve_unix(Pool(Path(config), identity, proxy, pid=os.getpid(), denied_paths=denied_paths)))
    except (OSError, ValueError, TimeoutError) as exc:
        print(str(exc) or type(exc).__name__, file=sys.stderr)
        return 1
    finally:
        os.close(int(lock_fd))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
