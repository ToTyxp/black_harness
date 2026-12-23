"""Warm pool slot admission, lease control and turn finalization."""

import asyncio
from dataclasses import dataclass
import math
from pathlib import Path
import shutil
import time

from contracts.ports.runner_contract import AttemptIdentity, BudgetEnvelope, PoolBinding, StopConfirmation
from vocab.protocol import TEMP_FAILURE_EXIT_CODE, TURN_TIMEOUT_EXIT_CODE

from ._stops import record_stop, record_unstarted
from .app_server import RpcRejected
from .turn import Turn
from .wire import valid_lease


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


def budget_deadline_expired(budget: BudgetEnvelope | None, *, now: float | None = None) -> bool:
    if budget is None or budget.deadline_ts is None:
        return False
    deadline = budget.deadline_ts
    return (type(deadline) not in (int, float) or not math.isfinite(deadline)
            or (time.time() if now is None else now) >= deadline)


def _cleanup_turn_tmp(temporary: Path | None, stopped: bool, result: dict | None) -> None:
    if temporary is not None:
        retained = stopped is not True
        if not retained:
            try:
                shutil.rmtree(temporary)
            except OSError:
                retained = True
        if retained and result is not None:
            result["metrics"]["turn_tmp_retained"] = True


def _update_turn_result(turn: Turn, result: dict, stopped: bool, key: tuple[str, int] | None) -> None:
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


class PoolAdmission:
    """Manage reservations and stop evidence for pool turns."""

    def stop(self) -> None:
        self.stopping = True
        self.changed.set()
        for ready in (*self._waiting, *self._catalog_waiters):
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

    def _pending_result(self, pending: PendingTurn, replies: asyncio.Task, turn: Turn) -> dict | None:
        if pending.withdrawn:
            return turn.result(130, "turn_cancelled")
        if not (replies.done() or self.app.reader.done() or self.stopping):
            return None
        self._withdraw(pending)
        if replies.done():
            return turn.result(130, "turn_cancelled")
        if self.app.reader.done():
            return turn.result(TEMP_FAILURE_EXIT_CODE, "app_server_error", "Codex app-server closed its stream")
        return turn.result(TEMP_FAILURE_EXIT_CODE, "pool_draining")

    def _interrupt_pending(self, request: dict, entry: PendingTurn) -> StopConfirmation:
        if (request["action"] != "interrupt" or not entry.identity or entry.withdrawn
                or request.get("thread_id") is not None or request.get("turn_id") is not None
                or request.get("request_id") != entry.identity.request_id
                or request.get("attempt_id") != entry.identity.attempt_id):
            return StopConfirmation(False, "binding_mismatch")
        return self._withdraw(entry)

    async def _turn_control(self, request: dict) -> StopConfirmation:
        lease, generation = request.get("lease_id"), request.get("generation")
        if request.get("pool_instance_id") != self.pool_instance_id or not valid_lease(lease, generation):
            return StopConfirmation(False, "binding_mismatch")
        key = (lease, generation)
        entry = self.bindings.get(key)
        if isinstance(entry, PendingTurn):
            return self._interrupt_pending(request, entry)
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

    async def _finalize_turn_execution(
        self, turn: Turn, task: asyncio.Task, replies: asyncio.Task, key: tuple[str, int] | None,
        temporary: Path | None, result: dict | None,
    ) -> None:
        stopped = False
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
            _cleanup_turn_tmp(temporary, stopped, result)
            del self.turns[turn]
            turn.detached.set()
            self.last_turn_finished = time.monotonic()
            self.changed.set()
        if result is not None:
            _update_turn_result(turn, result, stopped, key)
