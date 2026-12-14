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

from contracts.runner_contract import MODEL_CATALOG_OFFLINE_RETRY_DELAY_SEC

from ._defaults import POOL_IDLE_POLL_SEC, POOL_IDLE_TIMEOUT_SEC, POOL_REQUEST_TIMEOUT_SEC
from .app_server import AppServer, RpcRejected
from .catalog import PoolCatalog, parse_model_catalog as parse_model_catalog
from .home import (
    inherited_effort, inherited_model, native_config_digest, prepare_home, proxy_digest,
    write_private,
)
from .model_tiers import resolve_service_tier_candidates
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
        try:
            return await self._ask({"method": method, "params": params})
        except (OSError, ValueError):
            return approval_payload(method, params), False

    async def confirm_start(self, attempt_id: str) -> None:
        await self.send({"started_attempt_id": attempt_id})

    async def reserve_attempt(self, previous: str) -> str | None:
        result, _ = await self._ask({"reserve_attempt": previous})
        return result.get("attempt_id")

    async def _ask(self, message: dict) -> tuple[dict, bool]:
        request_id = next(self.ids)
        future = asyncio.get_running_loop().create_future()
        self.waiting[request_id] = future
        try:
            await self.send({"approval_id": request_id, **message})
            return await future
        finally:
            self.waiting.pop(request_id, None)


class Pool(PoolCatalog):
    def __init__(self, config: Path, identity: dict, proxy: dict[str, str], *, pid: int | None = None, denied_paths: tuple[str, ...] = ()) -> None:
        super().__init__(MODEL_CATALOG_OFFLINE_RETRY_DELAY_SEC)
        self.config = config
        self.identity = identity
        self.proxy = proxy
        self.pid = pid
        self.denied_paths = tuple(denied_paths)
        self.app = AppServer()
        self.home: Path | None = None
        self.default_effort = None
        self.default_model = None
        self.turns = set()
        self.recent = {}
        self.token = secrets.token_urlsafe(32)
        self.stopping = False
        self._app_shutdown: asyncio.Task[bool] | None = None
        self.changed = asyncio.Event()
        self.last_turn_finished = time.monotonic()

    def stop(self) -> None:
        self.stopping = True
        self.changed.set()

    def _stop_app(self) -> None:
        self.stop()
        if self._app_shutdown is None:
            self._app_shutdown = asyncio.create_task(self.app.close())

    async def _detach_turn(self, turn: Turn) -> bool:
        # Turn.detach calls _stop_app when it cannot confirm an interrupt.
        await turn.detach()
        start = turn.start_call
        if start is not None and not start.cancelled():
            # A lost start reply may leave a running turn with no ID to interrupt.
            failure = start.exception()
            if isinstance(failure, OSError) and not isinstance(failure, RpcRejected):
                self._stop_app()
        if self._app_shutdown is not None:
            return await asyncio.shield(self._app_shutdown)
        return True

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
            request = decode(await asyncio.wait_for(reader.readline(), POOL_REQUEST_TIMEOUT_SEC))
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
            await connection.send({"status": 75, "reason": "pool_draining", "start_unknown": False})
            return
        turn_request = request["turn"]
        effective_model = turn_request.get("model") or self.default_model or self.catalog_default_model
        await self._ensure_model_catalog(effective_model=effective_model)
        if self.stopping:
            await connection.send({"status": 75, "reason": "pool_draining", "start_unknown": False})
            return
        effective_model = turn_request.get("model") or self.default_model or self.catalog_default_model
        tier_candidates = resolve_service_tier_candidates(
            turn_request.get("service_tier"),
            effective_model,
            self.model_tiers,
            self.active_unsupported_tiers(),
        )
        turn = Turn(
            self.app,
            turn_request,
            connection.approve,
            self._stop_app,
            self.default_effort,
            tier_candidates=tier_candidates,
            reserve_attempt=connection.reserve_attempt,
            confirm_start=connection.confirm_start,
            model_key=effective_model or "",
            record_unsupported_tier=self._record_unsupported_tier,
        )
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
                if result["reason"] == "turn_loop_breaker":
                    await connection.send(result)
                    result = None
        finally:
            for pending in (task, replies):
                if not pending.done():
                    pending.cancel()
            await asyncio.gather(task, replies, return_exceptions=True)
            try:
                stopped = await self._detach_turn(turn)
            finally:
                self.turns.remove(turn)
                self.last_turn_finished = time.monotonic()
                self.changed.set()
        if result is not None:
            if turn.attempt_id in turn.started_attempt_ids:
                result["start_unknown"] = False
            # Timeout salvage can inspect the worktree as soon as the client receives the result.
            if result["status"] in (75, 124):
                result["can_retry_salvage"] = stopped
            await connection.send(result)

    async def serve(self, listen: PoolListener) -> None:
        state_path = self.config / STATE
        try:
            home = prepare_home(self.config, self.proxy, self.denied_paths, codex_bin=self.identity.get("codex"))
            self.home = home
            self.default_effort = inherited_effort(home)
            self.default_model = inherited_model(home)
            await self.app.start(self.identity["codex"], home, self.proxy)
            await self._refresh_model_catalog()
            async with listen(self.session) as address:
                write_private(state_path, encode({**address, "token": self.token}))
                while True:
                    idle = time.monotonic() - self.last_turn_finished
                    if not self.turns and (self.stopping or self.app.reader.done() or idle >= POOL_IDLE_TIMEOUT_SEC):
                        break
                    self.changed.clear()
                    with suppress(TimeoutError):
                        await asyncio.wait_for(self.changed.wait(), POOL_IDLE_POLL_SEC)
        finally:
            try:
                if self._app_shutdown is not None:
                    await asyncio.shield(self._app_shutdown)
                else:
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
        proxy, denied_paths = boot.get("proxy"), boot.get("denied_paths")
        if (
            not isinstance(proxy, dict) or any(not isinstance(value, str) for value in proxy.values())
            or not isinstance(denied_paths, list) or any(not isinstance(path, str) for path in denied_paths)
        ):
            raise PoolProtocolError("Invalid pool bootstrap payload")
        cfg_path = Path(config)
        identity = {
            "codex": codex,
            "snapshot_root": snapshot_root,
            "proxy_digest": proxy_digest(proxy),
            "config_digest": native_config_digest(cfg_path),
        }
        asyncio.run(_serve_unix(Pool(cfg_path, identity, proxy, pid=os.getpid(), denied_paths=tuple(denied_paths))))
    except (OSError, ValueError, TimeoutError) as exc:
        print(str(exc) or type(exc).__name__, file=sys.stderr)
        return 1
    finally:
        os.close(int(lock_fd))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
