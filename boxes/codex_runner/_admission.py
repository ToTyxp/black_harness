"""Warm pool slot admission, lease control and turn finalization."""

import asyncio
from dataclasses import dataclass, field
import math
import time

from contracts.ports.runner_contract import AttemptIdentity, BudgetEnvelope, PoolBinding, StopConfirmation
from vocab.protocol import TEMP_FAILURE_EXIT_CODE

from ._stops import record_unstarted
from .turn import Turn
from .wire import valid_lease


@dataclass(frozen=True)
class StoppedTurn:
    binding: PoolBinding
    request_id: str | None
    attempt_id: str | None


@dataclass(frozen=True)
class PendingTurn:
    ready: asyncio.Future
    cwd: str
    turn_tmp: str | None
    identity: AttemptIdentity | None = None
    revoked: asyncio.Event = field(default_factory=asyncio.Event)

    @property
    def withdrawn(self) -> bool:
        return self.revoked.is_set()


def budget_deadline_expired(budget: BudgetEnvelope | None, *, now: float | None = None) -> bool:
    if budget is None or budget.deadline_ts is None:
        return False
    deadline = budget.deadline_ts
    return (type(deadline) not in (int, float) or not math.isfinite(deadline)
            or (time.time() if now is None else now) >= deadline)


class PoolAdmission:
    """Manage reservations and stop evidence for pool turns."""

    def stop(self) -> None:
        self.stopping = True
        self._wake_waiters()

    def _wake_waiters(self) -> None:
        self.changed.set()
        for ready in (*self._waiting, *self._catalog_waiters):
            if not ready.done():
                ready.set_result(None)

    def _admit_waiters(self) -> None:
        # Reserve before waking so concurrent releases cannot grant the same slot twice.
        if self.stopping or self.phase != "OPEN" or self.app.reader.done():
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
        self.changed.set()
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
        pending.revoked.set()
        self._release_slot(pending.ready)
        if not pending.ready.done():
            pending.ready.set_result(None)
        if pending.identity is None:
            return StopConfirmation(False, "binding_unknown")
        return record_unstarted(self.config, pending.identity, self.pool_instance_id)

    def _pending_result(self, pending: PendingTurn, replies: asyncio.Task) -> dict | None:
        if not (pending.withdrawn or replies.done() or self.app.reader.done()
                or self.stopping or self.phase != "OPEN"):
            return None
        cancelled = pending.withdrawn or replies.done()
        if not pending.withdrawn:
            self._withdraw(pending)
        reason = "app_server_error" if self.app.reader.done() else "pool_draining"
        return dict(status=130 if cancelled else TEMP_FAILURE_EXIT_CODE,
                    reason="turn_cancelled" if cancelled else reason, started_attempt_ids=[],
                    pool_instance_id=self.pool_instance_id, start_unknown=False)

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
