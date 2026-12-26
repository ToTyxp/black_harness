"""Retain uncertain turns until tree completion or exclusive pool reaping."""

import asyncio
from dataclasses import dataclass
import logging
from pathlib import Path
import secrets
import time

from contracts.policies.model_policy import DETACH_TIMEOUT_SEC, STALLED_DETACH_TIMEOUT_SEC
from contracts.ports.runner_contract import AttemptIdentity
from contracts.primitives.atomic_io import rmtree_owned
from vocab.protocol import TEMP_FAILURE_EXIT_CODE, TURN_TIMEOUT_EXIT_CODE

from ._admission import StoppedTurn, UnstartedTurn
from ._defaults import POOL_REQUEST_TIMEOUT_SEC, PROCESS_SHUTDOWN_TIMEOUT_SEC
from ._stops import read_stop, record_detaching_unstarted, record_stop, remove_start
from .turn import Turn


def _unstarted(turn: Turn) -> UnstartedTurn | None:
    if (turn.turn_id or turn.start_unknown or not turn.attempt_id or turn.attempt_id in turn.started_attempt_ids
            or not turn.request.get("request_id") or not turn.request.get("lease_id")):
        return None
    identity = AttemptIdentity(turn.request["request_id"], turn.attempt_id,
                               turn.request["lease_id"], turn.request["generation"])
    return UnstartedTurn(identity, turn.pool_instance_id)


def _cleanup_turn_tmp(temporary: Path | None, stopped: bool, result: dict | None) -> None:
    if temporary is not None:
        retained = stopped is not True
        if not retained:
            try:
                rmtree_owned(temporary)
            except OSError:
                retained = True
        if retained and result is not None:
            result["metrics"]["turn_tmp_retained"] = True


def _update_turn_result(turn: Turn, result: dict, stopped: bool, key: tuple[str, int] | None) -> None:
    # Detach can resolve a start after Turn.result() captured the failure.
    result.update(turn_id=turn.turn_id, started_attempt_ids=list(turn.started_attempt_ids),
                  start_unknown=turn.pool_exited or turn.start_unknown, pool_exited=turn.pool_exited)
    result["stop_unconfirmed"] = not stopped
    if not stopped and result["status"] == 0:
        result.update(status=TEMP_FAILURE_EXIT_CODE, reason="stop_unconfirmed")
    if turn.pool_exited and result["status"] == 0:
        result.update(status=TEMP_FAILURE_EXIT_CODE, reason="app_server_error")
    # Timeout salvage can inspect the worktree as soon as the client receives the result.
    if result["status"] in (TEMP_FAILURE_EXIT_CODE, TURN_TIMEOUT_EXIT_CODE):
        result["can_retry_salvage"] = stopped and not (turn.pool_exited and key is not None)


@dataclass(frozen=True)
class Detached:
    task: asyncio.Task
    ready: asyncio.Future
    temporary: Path | None
    since: float


class PoolTurnSupervisor:
    def _record_stop(self, turn: Turn) -> None:
        if not turn.request.get("lease_id"):
            return
        binding = turn.prepared or turn.binding()
        key = binding.lease_id, binding.generation
        receipt = StoppedTurn(binding, turn.request.get("request_id"), turn.attempt_id)
        self.bindings[key] = receipt
        if receipt.request_id and receipt.attempt_id:
            identity = AttemptIdentity(receipt.request_id, receipt.attempt_id, *key)
            record_stop(self.config, receipt.request_id, receipt.attempt_id, binding)
            remove_start(self.config, identity)

    async def _detach_turn(self, turn: Turn) -> bool:
        try:
            await turn.detach()
            return True
        except (OSError, ValueError):
            return False

    def _settled(self, turn, temporary, stopped, result=None):
        try:
            if stopped and (entry := _unstarted(turn)):
                self._persist_unstarted(entry)
            elif stopped and (turn.turn_id or turn.prepared):
                self._record_stop(turn)
        except OSError:
            logging.exception("Cannot persist stop for attempt %s", turn.attempt_id)
            self._begin_draining()
        finally:
            if turn.request.get("lease_id"):
                key = turn.request["lease_id"], turn.request["generation"]
                entry = self.bindings.get(key)
                if entry is turn or (turn.pool_exited and isinstance(entry, StoppedTurn)):
                    self.bindings.pop(key, None)
            _cleanup_turn_tmp(temporary, stopped, result)
            del self.turns[turn]
            turn.final_settled.set()
            self.last_turn_finished = time.monotonic()
            self.changed.set()

    def _retain_detached(self, turn, cleanup, ready, temporary, result):
        self.detaching[turn] = Detached(cleanup, ready, temporary, time.monotonic())
        cleanup.add_done_callback(lambda _: self.changed.set())
        self._check_pressure()
        self.changed.set()
        if temporary and result is not None:
            result["metrics"]["turn_tmp_retained"] = True
        # A dispatched start already owns its receipt, even if its reply is still in flight.
        if turn.prepared is not None or turn.start_call is not None or not (entry := _unstarted(turn)):
            return
        try:
            record_detaching_unstarted(self.config, entry.identity, entry.pool_instance_id, turn.rpc.process.pid)
        except OSError:
            logging.exception("Cannot persist detaching attempt %s", turn.attempt_id)
            self._begin_draining()
            if result is not None:
                # Without durable evidence a client must remain eligible for the authorized absence fence.
                result.update(pool_instance_id=None, start_unknown=True)

    async def _finalize_turn_execution(self, turn, task, replies, key, temporary, result, ready):
        deadline = time.monotonic() + DETACH_TIMEOUT_SEC
        for pending in (task, replies):
            if not pending.done():
                pending.cancel()
        await asyncio.gather(task, replies, return_exceptions=True)
        cleanup = asyncio.create_task(self._detach_turn(turn))
        try:
            await asyncio.wait((cleanup,), timeout=max(0, deadline - time.monotonic()))
            stopped = cleanup.done() and cleanup.result()
            if self.app.reader.done():
                self._stop_app()
                await asyncio.wait((self._app_shutdown,), timeout=max(0, deadline - time.monotonic()))
                stopped = self._app_shutdown.done() and self._app_shutdown.result()
            if result is not None:
                _update_turn_result(turn, result, stopped, key)
            if stopped:
                self._settled(turn, temporary, True, result)
            else:
                self._retain_detached(turn, cleanup, ready, temporary, result)
        finally:
            turn.detached.set()

    def _begin_draining(self):
        if self.phase == "OPEN":
            self.phase = "DRAINING"
            self.changed.set()

    def _check_pressure(self):
        if self.phase != "OPEN" or not self.detaching:
            return
        oldest = min(item.since for item in self.detaching.values())
        if (self.stopping or self.app.reader.done()
                or len(self._slots) >= self._limits.max_active_turns
                or sum(self._slots.values()) >= self._limits.max_active_write_turns
                or time.monotonic() - oldest >= STALLED_DETACH_TIMEOUT_SEC):
            self._begin_draining()

    def _release_detached(self, turn):
        item = self.detaching.pop(turn)
        try:
            self._settled(turn, item.temporary, True)
        finally:
            self._release_slot(item.ready)

    async def supervise(self):
        for turn, item in tuple(self.detaching.items()):
            if item.task.done() and item.task.result():
                self._release_detached(turn)
        self._check_pressure()
        if (self.phase != "DRAINING" or len(self.turns) != len(self.detaching)
                or len(self._slots) != len(self.detaching)):
            return
        self.phase = "REAPING"
        await self._close_catalog_refresh()
        tasks = [item.task for item in self.detaching.values()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self._app_shutdown is None:
            self._app_shutdown = asyncio.create_task(self.app.close())
        if not await self._app_shutdown:
            await asyncio.wait_for(self.app.process.wait(), PROCESS_SHUTDOWN_TIMEOUT_SEC)
            if not await self.app.close():
                raise RuntimeError("App-server exit unconfirmed")
        for turn in tuple(self.detaching):
            if turn.start_call:
                turn.start_call.cancel()
                await asyncio.gather(turn.start_call, return_exceptions=True)
            self._release_detached(turn)
        if not self.stopping:
            self._app_shutdown = None
            self._forget_persisted_stops()
            self.pool_instance_id = secrets.token_hex(16)
            self.app = self.app.replacement()
            try:
                await self._start_app()
                if self.app.reader.done():
                    raise ConnectionError("Replacement app-server closed during startup")
            except Exception:
                self.stop("app_server_error")
                # Let waiting sessions send their withdrawal before serve tears down the loop.
                async with asyncio.timeout(POOL_REQUEST_TIMEOUT_SEC):
                    while self.pending:
                        self.changed.clear()
                        await self.changed.wait()
                raise
            if not self.stopping:
                self.phase = "OPEN"
                self._admit_waiters()

    def _forget_persisted_stops(self):
        for key, entry in tuple(self.bindings.items()):
            if isinstance(entry, UnstartedTurn):
                self._persist_unstarted(entry)
                continue
            if not isinstance(entry, StoppedTurn):
                continue
            if (not entry.request_id or not entry.attempt_id
                    or read_stop(self.config, entry.request_id, entry.attempt_id,
                                 entry.binding, lambda _: False).confirmed):
                del self.bindings[key]
