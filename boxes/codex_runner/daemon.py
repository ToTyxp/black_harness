"""Detached Unix-socket broker for a single warm Codex app-server."""

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager, suppress
from functools import partial
from itertools import count
import os
from pathlib import Path
import secrets
import signal
import sys
import time

from contracts.runner_contract import (
    DEFAULT_SERVICE_TIER_PREFERENCE, MODEL_CATALOG_OFFLINE_RETRY_DELAY_SEC, MODEL_CATALOG_REFRESH_TTL_SEC,
    MODEL_CATALOG_RETRY_COOLDOWN_SEC, MODEL_CATALOG_TIMEOUT_SEC, SERVICE_TIER_FALLBACK_TTL_SEC,
)

from .app_server import AppServer, RpcError, RpcRejected
from .home import (
    MODELS_CACHE_FILE, inherited_effort, inherited_model, native_config_digest, prepare_home, proxy_digest,
    write_private,
)
from .transport import SOCKET_NAME, new_socket_path, remove_socket
from .turn import Turn, resolve_service_tier_candidates
from .wire import MESSAGE_LIMIT, STATE, PoolProtocolError, approval_payload, decode, encode, read_state


SessionHandler = Callable[[asyncio.StreamReader, asyncio.StreamWriter], Awaitable[None]]
PoolListener = Callable[[SessionHandler], AbstractAsyncContextManager[dict[str, str]]]
MODEL_CATALOG_MAX_PAGES = 5


def is_method_not_found_error(exc: RpcRejected) -> bool:
    if isinstance(exc.error, dict) and exc.error.get("code") == -32601:
        return True
    return "unknown method" in str(exc).lower()


def parse_model_catalog(entries: object) -> tuple[dict[str, frozenset[str]], str | None]:
    tiers_by_model: dict[str, frozenset[str]] = {}
    default_model: str | None = None
    if not isinstance(entries, list):
        return tiers_by_model, default_model
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        names = tuple(
            name.strip()
            for key in ("model", "id")
            if isinstance(name := entry.get(key), str) and name.strip()
        )
        if not names:
            continue
        if entry.get("isDefault") is True and default_model is None:
            default_model = names[0]
        supported: set[str] = set()
        raw_tiers = entry.get("serviceTiers")
        if isinstance(raw_tiers, list):
            for item in raw_tiers:
                if isinstance(item, dict) and isinstance(tid := item.get("id"), str) and tid.strip():
                    supported.add(tid.strip().lower())
        raw_additional = entry.get("additionalSpeedTiers")
        if isinstance(raw_additional, list):
            for item in raw_additional:
                if isinstance(item, str) and item.strip():
                    supported.add(item.strip().lower())
        raw_default = entry.get("defaultServiceTier")
        if isinstance(raw_default, str) and raw_default.strip():
            supported.add(raw_default.strip().lower())
        if supported:
            frozen = frozenset(supported)
            for name in names:
                tiers_by_model[name] = frozen
    return tiers_by_model, default_model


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
        self.home: Path | None = None
        self.default_effort = None
        self.default_model = None
        self.catalog_default_model = None
        self.model_tiers: dict[str, frozenset[str]] = {}
        self.unsupported_tiers: dict[str, dict[str, float]] = {}
        self.catalog_timeout_sec = MODEL_CATALOG_TIMEOUT_SEC
        self.catalog_offline_retry_delay_sec = MODEL_CATALOG_OFFLINE_RETRY_DELAY_SEC
        self.catalog_retry_cooldown_sec = MODEL_CATALOG_RETRY_COOLDOWN_SEC
        self.catalog_refresh_ttl_sec = MODEL_CATALOG_REFRESH_TTL_SEC
        self.fallback_ttl_sec = SERVICE_TIER_FALLBACK_TTL_SEC
        self._catalog_lock = asyncio.Lock()
        self._catalog_loaded = False
        self._catalog_loaded_at = 0.0
        self._catalog_cold_retry_done = False
        self._catalog_unsupported = False
        self._last_catalog_attempt = 0.0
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

    def _record_unsupported_tier(self, model_key: str, tier: str, *, now: float | None = None) -> None:
        current = time.monotonic() if now is None else now
        self.unsupported_tiers.setdefault(model_key, {})[tier] = current + self.fallback_ttl_sec

    def active_unsupported_tiers(self, *, now: float | None = None) -> dict[str, set[str]]:
        current = time.monotonic() if now is None else now
        active: dict[str, set[str]] = {}
        expired_models: list[str] = []
        for model_key, entries in self.unsupported_tiers.items():
            live = {tier: expires for tier, expires in entries.items() if expires > current}
            if live:
                entries.clear()
                entries.update(live)
                active[model_key] = set(live)
            else:
                expired_models.append(model_key)
        for model_key in expired_models:
            self.unsupported_tiers.pop(model_key, None)
        return active

    def _catalog_needs_refresh(self, effective_model: str | None = None, *, now: float | None = None) -> bool:
        """Return whether the catalog must be fetched initially or refreshed after a degraded snapshot TTL."""
        if self._catalog_unsupported:
            return False
        current = time.monotonic() if now is None else now
        if self._last_catalog_attempt and (current - self._last_catalog_attempt) < self.catalog_retry_cooldown_sec:
            return False
        if not self._catalog_loaded:
            return True
        preferred = DEFAULT_SERVICE_TIER_PREFERENCE[0] if DEFAULT_SERVICE_TIER_PREFERENCE else ""
        if not preferred:
            return False
        target = effective_model or self.default_model or self.catalog_default_model
        if target and preferred in self.model_tiers.get(target, ()):
            return False
        return (current - self._catalog_loaded_at) >= self.catalog_refresh_ttl_sec

    def _is_offline_bundled_fallback(
        self,
        merged: Mapping[str, frozenset[str]],
        effective_model: str | None = None,
    ) -> bool:
        """Return whether model/list likely served Codex's offline bundled table without writing models_cache.json."""
        if self.home is None or (self.home / MODELS_CACHE_FILE).is_file():
            return False
        preferred = DEFAULT_SERVICE_TIER_PREFERENCE[0] if DEFAULT_SERVICE_TIER_PREFERENCE else ""
        if not preferred:
            return False
        target = effective_model or self.default_model or self.catalog_default_model
        if target:
            return preferred not in merged.get(target, ())
        return not any(preferred in tiers for tiers in merged.values())

    async def _fetch_model_catalog(
        self,
        deadline: float,
    ) -> tuple[dict[str, frozenset[str]], str | None, bool]:
        cursor = None
        merged: dict[str, frozenset[str]] = {}
        default_model = None
        complete = True
        for _ in range(MODEL_CATALOG_MAX_PAGES):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                complete = False
                break
            params: dict[str, object] = {"includeHidden": True, "limit": 100}
            if cursor:
                params["cursor"] = cursor
            try:
                response = await self.app.call("model/list", params, timeout=remaining)
            except RpcRejected as exc:
                if is_method_not_found_error(exc):
                    self._catalog_unsupported = True
                complete = False
                break
            except (RpcError, TimeoutError, OSError):
                complete = False
                break
            page_tiers, page_default = parse_model_catalog(response.get("data"))
            merged.update(page_tiers)
            if default_model is None and page_default is not None:
                default_model = page_default
            next_cursor = response.get("nextCursor")
            if not isinstance(next_cursor, str) or not next_cursor or next_cursor == cursor:
                break
            cursor = next_cursor
        return merged, default_model, complete

    async def _ensure_model_catalog(self, *, effective_model: str | None = None) -> None:
        if not self._catalog_needs_refresh(effective_model):
            return
        await self._refresh_model_catalog(effective_model=effective_model)

    async def _refresh_model_catalog(self, *, effective_model: str | None = None) -> None:
        async with self._catalog_lock:
            now = time.monotonic()
            if not self._catalog_needs_refresh(effective_model, now=now):
                return
            if self._catalog_loaded and self.home is not None:
                (self.home / MODELS_CACHE_FILE).unlink(missing_ok=True)
            self._last_catalog_attempt = now
            deadline = now + self.catalog_timeout_sec
            merged, default_model, complete = await self._fetch_model_catalog(deadline)
            if (
                complete
                and merged
                and not self._catalog_loaded
                and not self._catalog_cold_retry_done
                and self._is_offline_bundled_fallback(merged, effective_model or default_model)
            ):
                self._catalog_cold_retry_done = True
                remaining = deadline - time.monotonic()
                if remaining > 0.5:
                    delay = min(self.catalog_offline_retry_delay_sec, max(0.0, remaining - 0.5))
                    if delay > 0:
                        await asyncio.sleep(delay)
                    retry_merged, retry_default, retry_complete = await self._fetch_model_catalog(deadline)
                    if retry_merged:
                        merged = retry_merged
                        if retry_default is not None:
                            default_model = retry_default
                        complete = retry_complete
            if merged:
                self.model_tiers = merged
                # Clear transient cold-start fallback entries once catalog confirms capability.
                for model_key, supported in merged.items():
                    if model_key in self.unsupported_tiers:
                        for tier in tuple(self.unsupported_tiers[model_key]):
                            if tier in supported or (tier == "fast" and "priority" in supported):
                                self.unsupported_tiers[model_key].pop(tier, None)
                        if not self.unsupported_tiers[model_key]:
                            self.unsupported_tiers.pop(model_key, None)
                offline_fallback = self._is_offline_bundled_fallback(merged, effective_model or default_model)
                if complete and not offline_fallback:
                    self._catalog_loaded = True
                    self._catalog_loaded_at = time.monotonic()
            if default_model is not None:
                self.catalog_default_model = default_model

    async def run_turn(self, request: dict, connection: TurnConnection) -> None:
        if self.stopping or request.get("identity") != self.identity:
            await connection.send({"status": 75, "reason": "pool_draining"})
            return
        turn_request = request["turn"]
        effective_model = turn_request.get("model") or self.default_model or self.catalog_default_model
        await self._ensure_model_catalog(effective_model=effective_model)
        if self.stopping:
            await connection.send({"status": 75, "reason": "pool_draining"})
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
                    if not self.turns and (self.stopping or self.app.reader.done() or idle >= 1800):
                        break
                    self.changed.clear()
                    with suppress(TimeoutError):
                        await asyncio.wait_for(self.changed.wait(), 0.5)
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
        if isinstance(boot.get("proxy"), dict):
            proxy = boot["proxy"]
            denied_paths = tuple(str(p) for p in (boot.get("denied_paths") or ()) if isinstance(p, str))
        else:
            proxy = boot
            denied_paths = ()
        cfg_path = Path(config)
        identity = {
            "codex": codex,
            "snapshot_root": snapshot_root,
            "proxy_digest": proxy_digest(proxy),
            "config_digest": native_config_digest(cfg_path),
        }
        asyncio.run(_serve_unix(Pool(cfg_path, identity, proxy, pid=os.getpid(), denied_paths=denied_paths)))
    except (OSError, ValueError, TimeoutError) as exc:
        print(str(exc) or type(exc).__name__, file=sys.stderr)
        return 1
    finally:
        os.close(int(lock_fd))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
