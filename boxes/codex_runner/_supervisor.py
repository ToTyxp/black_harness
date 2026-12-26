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

from ._admission import StoppedTurn
from ._stops import record_stop, record_unstarted, remove_start
from .turn import Turn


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
    result.update(turn_id=turn.turn_id, pool_exited=turn.pool_exited)
    result["stop_unconfirmed"] = not stopped
    if not stopped and result["status"] == 0:
        result.update(status=TEMP_FAILURE_EXIT_CODE, reason="stop_unconfirmed")
    if turn.pool_exited:
        result["start_unknown"] = True
        if result["status"] == 0:
            result.update(status=TEMP_FAILURE_EXIT_CODE, reason="app_server_error")
    elif turn.attempt_id in turn.started_attempt_ids:
        result["start_unknown"] = False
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
        binding = turn.binding() if turn.turn_id else turn.prepared
        key = binding.lease_id, binding.generation
        receipt = StoppedTurn(binding, turn.request.get("request_id"), turn.attempt_id)
        identity = None
        if receipt.request_id and receipt.attempt_id:
            identity = AttemptIdentity(receipt.request_id, receipt.attempt_id, *key)
            record_stop(self.config, receipt.request_id, receipt.attempt_id, binding)
        self.bindings[key] = receipt
        if identity:
            remove_start(self.config, identity)

    async def _detach_turn(self, turn: Turn) -> bool:
        try:
            await turn.detach()
            return True
        except (OSError, ValueError):
            return False

    def _settled(self, turn, temporary, stopped, result=None):
        try:
            if stopped and turn.prepared and not turn.turn_id and not turn.start_unknown:
                identity = AttemptIdentity(turn.request["request_id"], turn.attempt_id,
                                           turn.request["lease_id"], turn.request["generation"])
                record_unstarted(self.config, identity, turn.pool_instance_id)
                remove_start(self.config, identity)
            elif stopped and (turn.turn_id or turn.prepared):
                self._record_stop(turn)
        finally:
            if turn.request.get("lease_id"):
                key = turn.request["lease_id"], turn.request["generation"]
                if self.bindings.get(key) is turn or turn.pool_exited:
                    self.bindings.pop(key, None)
            _cleanup_turn_tmp(temporary, stopped, result)
            del self.turns[turn]
            self.last_turn_finished = time.monotonic()
            self.changed.set()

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
            if stopped:
                self._settled(turn, temporary, True, result)
            else:
                self.detaching[turn] = Detached(cleanup, ready, temporary, time.monotonic())
                cleanup.add_done_callback(lambda _: self.changed.set())
                self._check_pressure()
                self.changed.set()
                if temporary and result is not None:
                    result["metrics"]["turn_tmp_retained"] = True
            if result is not None:
                _update_turn_result(turn, result, stopped, key)
        finally:
            turn.detached.set()

    def _check_pressure(self):
        if self.phase != "OPEN" or not self.detaching:
            return
        oldest = min(item.since for item in self.detaching.values())
        if (self.stopping or self.app.reader.done()
                or len(self._slots) >= self._limits.max_active_turns
                or sum(self._slots.values()) >= self._limits.max_active_write_turns
                or time.monotonic() - oldest >= STALLED_DETACH_TIMEOUT_SEC):
            self.phase = "DRAINING"
            self._wake_waiters()

    def _release_detached(self, turn):
        item = self.detaching.pop(turn)
        try:
            self._settled(turn, item.temporary, True)
        except OSError:
            logging.exception("Cannot persist detached stop for attempt %s", turn.attempt_id)
            if self.phase == "OPEN":
                self.phase = "DRAINING"
                self._wake_waiters()
        finally:
            self._release_slot(item.ready)

    async def supervise(self):
        for turn, item in tuple(self.detaching.items()):
            if item.task.done() and item.task.result():
                self._release_detached(turn)
        self._check_pressure()
        if (self.phase != "DRAINING" or len(self.turns) != len(self.detaching)
                or len(self._slots) != len(self.detaching) or self._waiting or self._catalog_waiters):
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
            await self.app.process.wait()
            if not await self.app.close():
                raise RuntimeError("App-server exit unconfirmed")
        for turn in tuple(self.detaching):
            if turn.start_call:
                turn.start_call.cancel()
                await asyncio.gather(turn.start_call, return_exceptions=True)
            self._release_detached(turn)
        if not self.stopping:
            self._app_shutdown = None
            self.pool_instance_id = secrets.token_hex(16)
            self.app = self.app.replacement()
            await self._start_app()
            self.phase = "OPEN"
