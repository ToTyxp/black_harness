"""Detached Unix-socket broker for a single warm Codex app-server."""

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager, suppress
from dataclasses import asdict, dataclass
from functools import partial
from itertools import count
import os
from pathlib import Path
import secrets
import shutil
import signal
import sys
import time

from contracts.policies.model_policy import get_pool_policy
from contracts.ports.runner_contract import (
    MODEL_CATALOG_OFFLINE_RETRY_DELAY_SEC, AttemptIdentity, PoolBinding, StopConfirmation,
)
from vocab.protocol import TEMP_FAILURE_EXIT_CODE, TURN_TIMEOUT_EXIT_CODE

from ._defaults import POOL_IDLE_POLL_SEC, POOL_IDLE_TIMEOUT_SEC, POOL_REQUEST_TIMEOUT_SEC
from ._stops import has_record, record_start, record_stop, record_unstarted
from .app_server import AppServer, RpcRejected
from .catalog import PoolCatalog, parse_model_catalog as parse_model_catalog
from .home import (
    inherited_effort, inherited_model, native_config_digest, prepare_home, proxy_digest,
    write_private,
)
from .model_tiers import resolve_service_tier_candidates
from .transport import SOCKET_NAME, new_socket_path, remove_socket
from .turn import Turn
from .wire import MESSAGE_LIMIT, STATE, PoolProtocolError, approval_payload, decode, encode, read_state, valid_lease


SessionHandler = Callable[[asyncio.StreamReader, asyncio.StreamWriter], Awaitable[None]]
PoolListener = Callable[[SessionHandler], AbstractAsyncContextManager[dict[str, str]]]


@dataclass(frozen=True)
class StoppedTurn:
    binding: PoolBinding
    request_id: str | None
    attempt_id: str | None


@dataclass
class PendingTurn:
    ready: asyncio.Future
    identity: AttemptIdentity | None = None
    withdrawn: bool = False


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
        self.pool_instance_id = secrets.token_hex(16)
        self.turns: dict[Turn, asyncio.Task] = {}
        self._limits = get_pool_policy()
        self._waiting: dict[asyncio.Future, bool] = {}
        self._slots: dict[asyncio.Future, bool] = {}
        # Reserve before the catalog await. Retain only immutable stop evidence after detach.
        self.bindings: dict[tuple[str, int], PendingTurn | Turn | StoppedTurn] = {}
        self.recent = {}
        self.token = secrets.token_urlsafe(32)
        self.stopping = False
        self._app_shutdown: asyncio.Task[bool] | None = None
        self.changed = asyncio.Event()
        self.last_turn_finished = time.monotonic()

    def stop(self) -> None:
        self.stopping = True
        self.changed.set()
        for ready in self._waiting:
            if not ready.done():
                ready.set_result(None)

    def _admit_waiters(self) -> None:
        # Reserve before waking so concurrent releases cannot grant the same slot twice.
        if self.stopping or self.app.reader.done() or len(self._slots) >= self._limits.max_active_turns:
            return
        writes = sum(self._slots.values())
        for ready, is_write in tuple(self._waiting.items()):
            if len(self._slots) >= self._limits.max_active_turns:
                break
            if is_write and writes >= self._limits.max_active_write_turns:
                continue
            self._slots[ready] = self._waiting.pop(ready)
            writes += is_write
            ready.set_result(None)

    def _release_slot(self, ready: asyncio.Future) -> None:
        self._waiting.pop(ready, None)
        self._slots.pop(ready, None)
        self._admit_waiters()

    def _stop_app(self) -> None:
        self.stop()
        for turn in self.turns:
            turn.pool_exited = turn.start_unknown = True
            turn.route.completion.set()
        if self._app_shutdown is None:
            self._app_shutdown = asyncio.create_task(self.app.close())

    def _withdraw(self, pending: PendingTurn) -> StopConfirmation:
        # A grant may already be ready while its owner is still waiting to resume.
        # Fence both paths before writing evidence, even if the write fails.
        pending.withdrawn = True
        self._release_slot(pending.ready)
        if not pending.ready.done():
            pending.ready.set_result(None)
        if pending.identity is None:
            return StopConfirmation(False, "binding_unknown")
        return record_unstarted(self.config, pending.identity, self.pool_instance_id)

    async def _turn_control(self, request: dict) -> StopConfirmation:
        lease, generation = request.get("lease_id"), request.get("generation")
        if request.get("pool_instance_id") != self.pool_instance_id or not valid_lease(lease, generation):
            return StopConfirmation(False, "binding_mismatch")
        key = (lease, generation)
        entry = self.bindings.get(key)
        if isinstance(entry, PendingTurn):
            if (request["action"] != "interrupt" or not entry.identity or entry.withdrawn
                    or request.get("thread_id") is not None or request.get("turn_id") is not None
                    or request.get("request_id") != entry.identity.request_id
                    or request.get("attempt_id") != entry.identity.attempt_id):
                return StopConfirmation(False, "binding_mismatch")
            return self._withdraw(entry)
        if isinstance(entry, Turn):
            binding = entry.binding()
            identity = entry.request.get("request_id"), entry.attempt_id
        elif isinstance(entry, StoppedTurn):
            binding = entry.binding
            identity = entry.request_id, entry.attempt_id
        else:
            return StopConfirmation(False, "binding_unknown")
        if "request_id" in request and (request["request_id"], request.get("attempt_id")) != identity:
            return StopConfirmation(False, "binding_mismatch")
        if not binding or not binding.thread_id or not binding.turn_id:
            return StopConfirmation(False, "binding_unknown")
        if (request.get("thread_id") not in (None, binding.thread_id)
                or request.get("turn_id") not in (None, binding.turn_id)):
            return StopConfirmation(False, "binding_mismatch")
        if isinstance(entry, Turn) and request["action"] == "interrupt" and not entry.pool_exited:
            # Use the same detach path as a disconnected owner, including child turns.
            task = self.turns[entry]
            if not task.cancelling():
                task.cancel()
            await entry.detached.wait()
        confirmed = self.bindings.get(key) == StoppedTurn(binding, *identity)
        return StopConfirmation(confirmed, "stopped" if confirmed else "stop_unconfirmed",
                                self.pool_instance_id, binding.thread_id, binding.turn_id)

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
        active_writes = sum(self._slots.values())
        queued_writes = sum(self._waiting.values())
        latest = max(self.turns, key=lambda turn: turn.usage.last_updated, default=None)
        metrics = latest.usage.snapshot() if latest and latest.usage.last_updated else self.recent
        return {
            "running": True, "stopping": self.stopping, "pool_instance_id": self.pool_instance_id,
            "pid": self.app.process.pid if self.pid is None else self.pid, **self.identity,
            "active_turns": len(live), "live_turns": live,
            "max_active_turns": self._limits.max_active_turns,
            "max_active_write_turns": self._limits.max_active_write_turns,
            "active_write_turns": active_writes, "active_read_turns": len(self._slots) - active_writes,
            "queued_write_turns": queued_writes, "queued_read_turns": len(self._waiting) - queued_writes,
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

    async def run_turn(self, request: dict, connection: TurnConnection) -> None:
        if self.stopping or request.get("identity") != self.identity:
            await connection.send({
                "frame_type": "result", "status": TEMP_FAILURE_EXIT_CODE, "reason": "pool_draining",
                "start_unknown": False, "pool_instance_id": self.pool_instance_id,
            })
            return
        turn_request = request["turn"]
        lease, generation = turn_request.get("lease_id"), turn_request.get("generation")
        key = None
        pending = PendingTurn(asyncio.get_running_loop().create_future())
        if lease is not None or generation is not None:
            if not valid_lease(lease, generation):
                raise PoolProtocolError("Invalid lease binding")
            key = (lease, generation)
            if turn_request.get("request_id") is not None and turn_request.get("budget") is not None:
                pending.identity = AttemptIdentity(turn_request["request_id"], turn_request["budget"]["attempt_id"],
                                                   lease, generation)
            if ((key in self.bindings and not isinstance(self.bindings[key], StoppedTurn))
                    or (pending.identity and has_record(self.config, pending.identity))):
                await connection.send({"frame_type": "result", "status": 74, "reason": "lease_busy", "start_unknown": False,
                                       "pool_instance_id": self.pool_instance_id})
                return
            self.bindings[key] = pending
        try:
            result = await self._run_turn(turn_request, connection, key, pending)
        finally:
            if key is not None and not isinstance(self.bindings[key], StoppedTurn):
                del self.bindings[key]
        if result is not None:
            await connection.send({"frame_type": "result", **result})

    async def _run_turn(
        self, turn_request: dict, connection: TurnConnection, key: tuple[str, int] | None, pending: PendingTurn,
    ) -> dict | None:
        effective_model = turn_request.get("model") or self.default_model or self.catalog_default_model
        await self._ensure_model_catalog(effective_model=effective_model)
        effective_model = turn_request.get("model") or self.default_model or self.catalog_default_model
        tier_candidates = resolve_service_tier_candidates(
            turn_request.get("service_tier"),
            effective_model,
            self.model_tiers,
            self.active_unsupported_tiers(),
        )

        async def confirm_start(attempt_id: str, binding: PoolBinding | None) -> None:
            # Persist both processes before the host can publish the binding.
            if binding and (request_id := turn_request.get("request_id")):
                record_start(self.config, request_id, attempt_id, binding, self.app.process.pid)
            await connection.confirm_start(attempt_id, binding)

        turn = Turn(
            self.app,
            turn_request,
            connection.approve,
            self._stop_app,
            self.default_effort,
            pool_instance_id=self.pool_instance_id,
            tier_candidates=tier_candidates,
            reserve_attempt=connection.reserve_attempt,
            confirm_start=confirm_start,
            model_key=effective_model or "",
            record_unsupported_tier=self._record_unsupported_tier,
        )
        if pending.withdrawn:
            return turn.result(130, "turn_cancelled")
        if self.stopping:
            self._withdraw(pending)
            return turn.result(TEMP_FAILURE_EXIT_CODE, "pool_draining")
        replies = asyncio.create_task(connection.receive())
        ready = pending.ready
        self._waiting[ready] = turn.is_write
        try:
            self._admit_waiters()
            await asyncio.wait((ready, replies, self.app.reader), return_when=asyncio.FIRST_COMPLETED)
            if pending.withdrawn:
                return turn.result(130, "turn_cancelled")
            if not (replies.done() or self.app.reader.done() or self.stopping):
                return await self._execute_turn(turn, replies, key)
            self._withdraw(pending)
            if replies.done():
                return turn.result(130, "turn_cancelled")
            if self.app.reader.done():
                return turn.result(TEMP_FAILURE_EXIT_CODE, "app_server_error", "Codex app-server closed its stream")
            return turn.result(TEMP_FAILURE_EXIT_CODE, "pool_draining")
        finally:
            if not pending.withdrawn:
                self._release_slot(ready)
            if not replies.done():
                replies.cancel()
                await asyncio.gather(replies, return_exceptions=True)

    async def _execute_turn(
        self, turn: Turn, replies: asyncio.Task, key: tuple[str, int] | None,
    ) -> dict | None:
        temporary = Path(turn.policy.turn_tmp) if turn.policy.turn_tmp else None
        if temporary is not None:
            try:
                temporary.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                temporary.mkdir(mode=0o700, exist_ok=False)
            except OSError as exc:
                return turn.result(TEMP_FAILURE_EXIT_CODE, "turn_tmp_unavailable", str(exc))
        task = asyncio.create_task(turn.run())
        self.turns[turn] = task
        if key is not None:
            self.bindings[key] = turn
        result = None
        stopped = False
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
            for pending in (task, replies):
                if not pending.done():
                    pending.cancel()
            await asyncio.gather(task, replies, return_exceptions=True)
            try:
                stopped = await self._detach_turn(turn)
                if self.app.reader.done():
                    self._stop_app()
                if (key is not None and stopped and not turn.pool_exited and not turn.route.active
                        and (turn.sid, turn.turn_id) in turn.route.completed):
                    receipt = StoppedTurn(turn.binding(), turn.request.get("request_id"), turn.attempt_id)
                    self.bindings[key] = receipt
                    if receipt.request_id and receipt.attempt_id:
                        record_stop(self.config, receipt.request_id, receipt.attempt_id, receipt.binding)
            finally:
                if temporary is not None:
                    retained = stopped is not True
                    if not retained:
                        try:
                            shutil.rmtree(temporary)
                        except OSError:
                            retained = True
                    if retained and result is not None:
                        result["metrics"]["turn_tmp_retained"] = True
                del self.turns[turn]
                turn.detached.set()
                self.last_turn_finished = time.monotonic()
                self.changed.set()
        if result is not None:
            result.update(turn_id=turn.turn_id, pool_exited=turn.pool_exited)
            if turn.pool_exited:
                result["start_unknown"] = True
                if result["status"] == 0:
                    result.update(status=TEMP_FAILURE_EXIT_CODE, reason="app_server_error")
            elif turn.attempt_id in turn.started_attempt_ids:
                result["start_unknown"] = False
            # Timeout salvage can inspect the worktree as soon as the client receives the result.
            if result["status"] in (TEMP_FAILURE_EXIT_CODE, TURN_TIMEOUT_EXIT_CODE):
                result["can_retry_salvage"] = stopped and not (turn.pool_exited and key is not None)
        return result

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
    raise SystemExit(main(sys.argv[1:]))
