"""Detached Unix-socket broker for a single warm Codex app-server."""

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager, suppress
from dataclasses import asdict, replace
from functools import partial
from itertools import count
import os
from pathlib import Path
import secrets
import signal
import sys
import time

from contracts.policies.model_policy import get_pool_policy
from contracts.ports.runner_contract import AttemptIdentity, PoolBinding, next_attempt_id
from vocab.protocol import TEMP_FAILURE_EXIT_CODE

from ._admission import PendingTurn, PoolAdmission, StoppedTurn, UnstartedTurn, budget_deadline_expired
from ._defaults import POOL_IDLE_POLL_SEC, POOL_IDLE_TIMEOUT_SEC, POOL_REQUEST_TIMEOUT_SEC, PROCESS_SHUTDOWN_TIMEOUT_SEC
from ._diagnostics import DAEMON_LOG, RollingLog
from ._stops import has_record, record_start
from ._supervisor import PoolTurnSupervisor
from .app_server import AppServer
from .catalog import PoolCatalog, parse_model_catalog as parse_model_catalog
from .home import (
    inherited_effort, inherited_model, native_config_digest, prepare_home, proxy_digest,
    private_directory, write_private,
)
from .model_tiers import resolve_service_tier_candidates
from .transport import SOCKET_NAME, new_socket_path, remove_socket
from .turn import Turn
from .wire import MESSAGE_LIMIT, STATE, PoolProtocolError, approval_payload, decode, encode, read_state, valid_lease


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

    async def receive(self) -> bool:
        """Return true only for an explicit cancellation on this turn's connection."""
        try:
            while True:
                reply = decode(await self.reader.readline())
                if reply == {"action": "cancel"}:
                    return True
                approval_id = reply.get("approval_id")
                result = reply.get("result")
                pending = self.waiting.get(approval_id) if type(approval_id) is int else None
                if pending is None or reply.get("frame_type") != pending[0] or not isinstance(result, dict):
                    raise PoolProtocolError("Invalid callback response")
                _, future = pending
                if not future.done():
                    rule = reply.get("rule")
                    future.set_result((result, reply.get("accepted") is True, rule if isinstance(rule, str) else ""))
        except (OSError, ValueError):
            return False

    async def approve(self, method: str, params: dict) -> tuple[dict, bool, str]:
        try:
            return await self._ask({"frame_type": "approval", "method": method, "params": params})
        except (OSError, ValueError):
            return approval_payload(method, params), False, "guard:rpc.callback_error"

    async def confirm_start(self, attempt_id: str, binding: PoolBinding | None) -> None:
        await self.send({"frame_type": "started_attempt", "started_attempt_id": attempt_id,
                         "pool_binding": asdict(binding) if binding else None})

    async def reserve_attempt(self, previous: str) -> str | None:
        result, _, _ = await self._ask({"frame_type": "reserve_attempt", "reserve_attempt": previous})
        return result.get("attempt_id")

    async def _ask(self, message: dict) -> tuple[dict, bool, str]:
        request_id = next(self.ids)
        future = asyncio.get_running_loop().create_future()
        self.waiting[request_id] = (message["frame_type"], future)
        try:
            await self.send({"approval_id": request_id, **message})
            return await future
        finally:
            self.waiting.pop(request_id, None)


class Pool(PoolTurnSupervisor, PoolAdmission, PoolCatalog):
    def __init__(self, config: Path, identity: dict, proxy: dict[str, str], *, pid: int | None = None, denied_paths: tuple[str, ...] = ()) -> None:
        super().__init__()
        self.config = config
        self.identity = identity
        self.proxy = proxy
        self.pid = pid
        self.denied_paths = tuple(denied_paths)
        self.app = AppServer()
        self.phase = "OPEN"
        self.detaching = {}
        self.home: Path | None = None
        self.default_effort = None
        self.default_model = None
        self.pool_instance_id = secrets.token_hex(16)
        self.turns: dict[Turn, asyncio.Task] = {}
        self.pending: set[PendingTurn] = set()
        self._limits = get_pool_policy()
        self._waiting: dict[asyncio.Future, bool] = {}
        self._catalog_waiters: set[asyncio.Future] = set()
        self._slots: dict[asyncio.Future, bool] = {}
        self.bindings: dict[tuple[str, int], PendingTurn | Turn | StoppedTurn | UnstartedTurn] = {}
        self.recent = {}
        self.token = secrets.token_urlsafe(32)
        self.observer_token = secrets.token_urlsafe(32)
        self.observer_path = config / "pool-observer.json"
        self.stopping = False
        self._watched_reader = None
        self._app_shutdown: asyncio.Task[bool] | None = None
        self.changed = asyncio.Event()
        self.last_turn_finished = time.monotonic()

    def status(self, *, public: bool = False) -> dict:
        live = [turn.snapshot(public=public) for turn in self.turns]
        active_writes = sum(self._slots.values())
        queued_writes = sum(self._waiting.values())
        latest = max(self.turns, key=lambda turn: turn.usage.last_updated, default=None)
        metrics = latest.usage.snapshot() if latest and latest.usage.last_updated else self.recent
        status = {
            "running": True, "phase": self.phase, "stopping": self.stopping,
            "active_turns": len(live), "live_turns": live,
            "max_active_turns": self._limits.max_active_turns,
            "max_active_write_turns": self._limits.max_active_write_turns,
            "active_write_turns": active_writes, "active_read_turns": len(self._slots) - active_writes,
            "queued_write_turns": queued_writes, "queued_read_turns": len(self._waiting) - queued_writes,
            "recent_tok_per_sec": metrics.get("tok_per_sec"), "cache_hit_rate": metrics.get("cache_hit_rate"),
        }

        if not public:
            pid = self.pid or (self.app.process.pid if self.app.process else os.getpid())
            status.update(self.identity, pool_instance_id=self.pool_instance_id, pid=pid)
            status["active_sandboxes"] = [
                {"cwd": item.cwd, "turn_tmp": item.turn_tmp}
                for item in (*self.pending, *(turn.policy for turn in self.turns))
            ]
        return status

    async def session(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            request = decode(await asyncio.wait_for(reader.readline(), POOL_REQUEST_TIMEOUT_SEC))
            token = request.get("token")
            if not isinstance(token, str):
                return
            action = request.get("action")
            connection = TurnConnection(reader, writer)
            if secrets.compare_digest(token.encode(), self.observer_token.encode()):
                if action == "status":
                    await connection.send(self.status(public=True))
                return
            if not secrets.compare_digest(token.encode(), self.token.encode()):
                return
            if action in ("status", "stop"):
                if action == "stop":
                    self.stop()
                await connection.send(self.status())
            elif action in ("confirm_stopped", "interrupt"):
                await connection.send(asdict(await self._turn_control(request)))
            elif action == "run":
                await self.run_turn(request, connection)
        except (OSError, ValueError, KeyError, TypeError, TimeoutError):
            pass
        finally:
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()

    def _pool_mismatch(self, turn_request):
        expected = turn_request.get("expected_pool_instance_id")
        if expected is not None and expected != self.pool_instance_id:
            # The rejecting pool has no binding to publish.
            return dict(status=TEMP_FAILURE_EXIT_CODE, reason="POOL_BINDING_MISMATCH",
                        start_unknown=False, can_retry_salvage=False)
        return None

    async def run_turn(self, request: dict, connection: TurnConnection) -> None:
        if mismatch := self._pool_mismatch(request["turn"]):
            await connection.send({"frame_type": "result", **mismatch})
            return
        if self.stopping or request.get("identity") != self.identity:
            await connection.send({
                "frame_type": "result", "status": TEMP_FAILURE_EXIT_CODE, "reason": "pool_draining",
                "start_unknown": False, "pool_instance_id": self.pool_instance_id,
            })
            return
        turn_request = request["turn"]
        lease, generation = turn_request.get("lease_id"), turn_request.get("generation")
        key = None
        identity = None
        if lease is not None or generation is not None:
            if not valid_lease(lease, generation):
                raise PoolProtocolError("Invalid lease binding")
            key = (lease, generation)
            if turn_request.get("request_id") is not None and turn_request.get("budget") is not None:
                identity = AttemptIdentity(turn_request["request_id"], turn_request["budget"]["attempt_id"],
                                           lease, generation)
            existing = self.bindings.get(key)
            if isinstance(existing, StoppedTurn):
                busy = (identity is not None and existing.matches(identity)) or not existing.can_forget(self.config)
            else:
                busy = existing is not None
            if busy or (identity and has_record(self.config, identity)):
                await connection.send({"frame_type": "result", "status": 74, "reason": "lease_busy", "start_unknown": False,
                                       "pool_instance_id": self.pool_instance_id})
                return
        policy = turn_request["sandbox_policy"]
        pending = PendingTurn(asyncio.get_running_loop().create_future(), policy["cwd"], policy["turn_tmp"], identity)
        self.pending.add(pending)
        if self.phase == "OPEN":
            self._watch_reader()
        if key is not None:
            self.bindings[key] = pending
        try:
            result = await self._run_turn(turn_request, connection, key, pending)
        finally:
            self.pending.discard(pending)
            self.changed.set()
            if key is not None and self.bindings.get(key) is pending:
                del self.bindings[key]
        if result is not None:
            if isinstance(entry := self.bindings.get(key), UnstartedTurn):
                entry.mark_unconfirmed(self.config, result)
            await connection.send({"frame_type": "result", **result})

    async def _run_turn(
        self, turn_request: dict, connection: TurnConnection, key: tuple[str, int] | None, pending: PendingTurn,
    ) -> dict | None:
        replies = None
        ready = pending.ready

        def listen() -> asyncio.Task:
            nonlocal replies
            if replies is None:
                replies = asyncio.create_task(connection.receive())
            return replies

        async def abort_catalog_wait(refresh: asyncio.Task[None]) -> None:
            self._catalog_waiters.add(ready)
            try:
                reader = listen()
                await asyncio.wait((refresh, reader, pending.revoked), return_when=asyncio.FIRST_COMPLETED)
                if not (pending.withdrawn or reader.done() or refresh.cancelled()):
                    refresh.result()
            finally:
                self._catalog_waiters.remove(ready)

        try:
            effective_model = turn_request.get("model") or self.default_model or self.catalog_default_model
            if self.phase == "OPEN":
                await self._ensure_model_catalog(effective_model=effective_model, abort_wait=abort_catalog_wait)
            reader = listen()
            if result := self._pending_result(pending, reader):
                return result
            self._waiting[ready] = turn_request["sandbox_policy"]["role"] == "worker"
            self._admit_waiters()
            if ready.done():
                await asyncio.sleep(0)  # Let the reader observe EOF even on immediate admission.
            else:
                await asyncio.wait((ready, reader, pending.revoked), return_when=asyncio.FIRST_COMPLETED)
            if result := self._pending_result(pending, reader):
                return result
            # Queued requests can outlive app-server replacement in the same daemon.
            if mismatch := self._pool_mismatch(turn_request):
                return mismatch
            turn = self._make_turn(turn_request, connection)
            return await self._execute_turn(turn, reader, key, pending)
        finally:
            if not any(item.ready is ready for item in self.detaching.values()):
                self._release_slot(ready)
            if replies is not None and not replies.done():
                replies.cancel()
                await asyncio.gather(replies, return_exceptions=True)

    def _make_turn(self, turn_request: dict, connection: TurnConnection) -> Turn:
        effective_model = turn_request.get("model") or self.default_model or self.catalog_default_model
        tier_candidates = resolve_service_tier_candidates(
            turn_request.get("service_tier"),
            effective_model,
            self.model_tiers,
            self.active_unsupported_tiers(),
        )

        def persist_start(turn, tid=None):
            if not (turn.attempt_id and turn_request.get("lease_id") and turn_request.get("request_id")):
                return
            if tid is None:
                if turn.prepared is not None:
                    return
                binding = replace(turn.binding(), turn_id=f"pending-{time.monotonic_ns()}")
            else:
                binding = replace(turn.prepared, turn_id=tid)
            try:
                record_start(self.config, turn_request["request_id"], turn.attempt_id, binding, turn.rpc.process.pid)
            except OSError:
                self._begin_draining()
                raise
            turn.prepared = binding

        def finish_attempt(turn):
            self._record_stop(turn)
            turn.prepared = None
            if turn_request.get("lease_id"):
                self.bindings[turn_request["lease_id"], turn_request["generation"]] = turn

        async def reserve(previous):
            expected = next_attempt_id(turn.budget.attempt_id, len(turn.started_attempt_ids))
            if turn_request.get("request_id") and turn_request.get("lease_id"):
                identity = AttemptIdentity(turn_request["request_id"], expected, turn_request["lease_id"],
                                           turn_request["generation"])
                if has_record(self.config, identity):
                    return None
                turn.attempt_id = expected
                turn.previous_turns = turn.route.active | turn.route.completed
                turn.turn_id = None
                turn.start_call = None
                persist_start(turn)
                granted = await connection.reserve_attempt(previous)
                if granted != expected:
                    return None
                return granted
            return await connection.reserve_attempt(previous)

        turn = Turn(
            self.app,
            turn_request,
            connection.approve,
            self.default_effort,
            pool_instance_id=self.pool_instance_id,
            tier_candidates=tier_candidates,
            persist_start=persist_start, finish_attempt=finish_attempt,
            reserve_attempt=reserve,
            confirm_start=connection.confirm_start,
            model_key=effective_model or "",
            record_unsupported_tier=self._record_unsupported_tier,
        )
        return turn

    async def _execute_turn(
        self, turn: Turn, replies: asyncio.Task, key: tuple[str, int] | None, pending: PendingTurn,
    ) -> dict | None:
        if budget_deadline_expired(turn.budget):
            turn.usage.started = time.monotonic()
            self._withdraw(pending)
            return turn.result(64, "budget_rejected", "Invalid or expired budget deadline")
        temporary = Path(turn.policy.turn_tmp) if turn.policy.turn_tmp else None
        if temporary is not None:
            try:
                temporary.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                temporary.mkdir(mode=0o700, exist_ok=False)
            except OSError as exc:
                self._withdraw(pending)
                return turn.result(TEMP_FAILURE_EXIT_CODE, "turn_tmp_unavailable", str(exc))
        task = asyncio.create_task(turn.run())
        self.turns[turn] = task
        self.pending.remove(pending)
        self._check_pressure()
        if key is not None:
            self.bindings[key] = turn
        result = None
        try:
            await asyncio.wait((task, replies, self.app.reader), return_when=asyncio.FIRST_COMPLETED)
            if self.app.reader.done():
                self._stop_app()
                result = turn.result(TEMP_FAILURE_EXIT_CODE, "app_server_error", "Codex app-server closed its stream")
            elif task.cancelled():
                result = turn.result(130, "turn_interrupted")
            elif task.done():
                result = task.result()
                if turn.usage.last_updated:
                    self.recent = result["metrics"]
            elif replies.result():
                result = turn.result(130, "turn_cancelled")
        finally:
            await self._finalize_turn_execution(turn, task, replies, key, temporary, result, pending.ready)
        return result

    def _set_observer(self, address: dict | None) -> None:
        try:
            if address is None:
                self.observer_path.unlink(missing_ok=True)
            else:
                write_private(self.observer_path, encode({**address, "token": self.observer_token}))
        except OSError as exc:
            # Flush startup diagnostics before publishing the control state.
            operation = "remove" if address is None else "write"
            with suppress(OSError):
                print(f"Cannot {operation} pool observer credentials: {exc}", file=sys.stderr, flush=True)

    async def _start_app(self):
        self.app.config = self.config
        self.app.instance = self.pool_instance_id
        await self.app.start(self.identity["codex"], self.home, self.proxy)
        self._watch_reader()
        await self._refresh_model_catalog()

    async def serve(self, listen: PoolListener) -> None:
        private_directory(self.config)
        self._set_observer(None)
        state_path = self.config / STATE
        try:
            home = prepare_home(self.config, self.proxy, self.denied_paths, codex_bin=self.identity.get("codex"))
            self.home = home
            self.default_effort = inherited_effort(home)
            self.default_model = inherited_model(home)
            await self._start_app()
            async with listen(self.session) as address:
                self._set_observer(address)
                write_private(state_path, encode({**address, "token": self.token}))
                while True:
                    await self.supervise()
                    idle = time.monotonic() - self.last_turn_finished
                    if (not self.turns and not self.pending
                            and (self.stopping or self.app.reader.done() or idle >= POOL_IDLE_TIMEOUT_SEC)):
                        break
                    self.changed.clear()
                    with suppress(TimeoutError):
                        await asyncio.wait_for(self.changed.wait(), POOL_IDLE_POLL_SEC)
        finally:
            self.stop()
            self._forget_persisted_stops()
            self._set_observer(None)
            try:
                state_path.unlink(missing_ok=True)
                await self._close_catalog_refresh()
            finally:
                if self._app_shutdown is not None:
                    exited = await asyncio.shield(self._app_shutdown)
                else:
                    exited = await self.app.close()
                if not exited:
                    # Keep the inherited pool lock until the child is reaped.
                    await asyncio.wait_for(self.app.process.wait(), PROCESS_SHUTDOWN_TIMEOUT_SEC)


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
            "config_digest": native_config_digest(cfg_path, tuple(denied_paths)),
        }
        asyncio.run(_serve_unix(Pool(cfg_path, identity, proxy, pid=os.getpid(), denied_paths=tuple(denied_paths))))
    except (OSError, ValueError, TimeoutError) as exc:
        print(str(exc) or type(exc).__name__, file=sys.stderr)
        return 1
    finally:
        os.close(int(lock_fd))
    return 0


if __name__ == "__main__":
    sys.stderr = RollingLog(sys.stderr.buffer, Path(sys.argv[1]) / DAEMON_LOG)
    raise SystemExit(main(sys.argv[1:]))
