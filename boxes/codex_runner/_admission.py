"""Warm pool slot admission, lease control and turn finalization."""

import asyncio
from dataclasses import dataclass, field
import logging
import math
import time

from contracts.policies.model_policy import DETACH_TIMEOUT_SEC
from contracts.ports.runner_contract import AttemptIdentity, BudgetEnvelope, PoolBinding, StopConfirmation
from vocab.protocol import TEMP_FAILURE_EXIT_CODE

from ._stops import has_record, read_stop, record_unstarted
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
    revoked: asyncio.Future = field(default_factory=asyncio.Future)

    @property
    def withdrawn(self) -> bool:
        return self.revoked.done()


def budget_deadline_expired(budget: BudgetEnvelope | None, *, now: float | None = None) -> bool:
    if budget is None or budget.deadline_ts is None:
        return False
    deadline = budget.deadline_ts
    return (type(deadline) not in (int, float) or not math.isfinite(deadline)
            or (time.time() if now is None else now) >= deadline)


class PoolAdmission:
    """Manage reservations and stop evidence for pool turns."""

    def stop(self, reason="pool_draining") -> None:
        self.stopping = True
        self.changed.set()
        for pending in tuple(self.pending):
            if not pending.withdrawn:
                self._withdraw(pending, reason)

    def _watch_reader(self):
        if self.app.reader is not self._watched_reader:
            self._watched_reader = self.app.reader
            self.app.reader.add_done_callback(self._reader_closed)

    def _reader_closed(self, reader):
        if self.phase == "OPEN" and reader is self.app.reader:
            self.stop("app_server_error")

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
        self.stop("app_server_error")
        for turn in self.turns:
            turn.pool_exited = True
            if turn.start_call is not None:
                turn.start_unknown = True
            turn.route.completion.set()
        if self._app_shutdown is None:
            self._app_shutdown = asyncio.create_task(self.app.close())

    def _withdraw(self, pending: PendingTurn, reason="turn_cancelled") -> StopConfirmation:
        # A grant may already be ready while its owner is still waiting to resume.
        # Fence both paths before writing evidence, even if the write fails.
        pending.revoked.set_result(reason)
        identity = pending.identity
        try:
            if identity is None:
                return StopConfirmation(False, "binding_unknown")
            return record_unstarted(self.config, identity, self.pool_instance_id)
        except OSError:
            # Keep the reservation across session cleanup and app replacement. It cannot prove a refund.
            self.bindings[identity.lease_id, identity.generation] = identity
            self._begin_draining()
            logging.exception("Cannot persist pending withdrawal for attempt %s", identity.attempt_id)
            return StopConfirmation(False, "stop_unconfirmed")
        finally:
            self._release_slot(pending.ready)

    def _pending_result(self, pending: PendingTurn, replies: asyncio.Task) -> dict | None:
        if not pending.withdrawn:
            if replies.done():
                self._withdraw(pending)
            elif self.stopping:
                self._withdraw(pending, "pool_draining")
            elif self.phase == "OPEN" and self.app.reader.done():
                self._withdraw(pending, "app_server_error")
            else:
                return None
        reason = pending.revoked.result()
        return dict(status=130 if reason == "turn_cancelled" else TEMP_FAILURE_EXIT_CODE,
                    reason=reason, started_attempt_ids=[], pool_instance_id=self.pool_instance_id,
                    start_unknown=False)

    def _interrupt_pending(self, request: dict, entry: PendingTurn) -> StopConfirmation:
        if (request["action"] != "interrupt" or not entry.identity or entry.withdrawn
                or request.get("thread_id") is not None or request.get("turn_id") is not None
                or request.get("request_id") != entry.identity.request_id
                or request.get("attempt_id") != entry.identity.attempt_id):
            return StopConfirmation(False, "binding_mismatch")
        return self._withdraw(entry)

    async def _turn_control(self, request: dict) -> StopConfirmation:
        lease, generation = request.get("lease_id"), request.get("generation")
        pool = request.get("pool_instance_id")
        interrupt = request["action"] == "interrupt"
        supplied = request.get("request_id"), request.get("attempt_id")
        unbound = request.get("thread_id") is None and request.get("turn_id") is None
        mismatch = StopConfirmation(False, "binding_mismatch")
        unknown = StopConfirmation(False, "binding_unknown")
        if not valid_lease(lease, generation):
            return mismatch
        key = (lease, generation)
        identity = None
        if "request_id" in request or "attempt_id" in request:
            try:
                identity = AttemptIdentity(*supplied, *key)
            except ValueError:
                return mismatch
        if pool is None and not (interrupt and identity and unbound):
            return mismatch
        entry = self.bindings.get(key)
        if isinstance(entry, StoppedTurn):
            binding = entry.binding
            if pool != binding.pool_instance_id or identity and supplied != (entry.request_id, entry.attempt_id):
                return mismatch
        elif pool not in (None, self.pool_instance_id):
            return mismatch
        elif isinstance(entry, PendingTurn):
            return self._interrupt_pending(request, entry)
        elif isinstance(entry, Turn):
            binding = entry.binding()
            if identity and supplied != (entry.request.get("request_id"), entry.attempt_id):
                return mismatch
        else:
            # No await between checking admission and fencing a late dispatch.
            if (entry is None and interrupt and identity and unbound and request.get("allow_unstarted_fence") is True
                    and not has_record(self.config, identity)):
                return record_unstarted(self.config, identity, self.pool_instance_id)
            return unknown
        if (request.get("thread_id") not in (None, binding.thread_id)
                or request.get("turn_id") not in (None, binding.turn_id)):
            return mismatch
        if isinstance(entry, Turn) and interrupt:
            if not binding.turn_id and not (identity and unbound):
                return unknown
            task = self.turns[entry]
            if not task.cancelling():
                task.cancel()
            try:
                await asyncio.wait_for(entry.final_settled.wait(), DETACH_TIMEOUT_SEC)
            except TimeoutError:
                return StopConfirmation(False, "stop_unconfirmed")
            binding = entry.binding()
            if identity and (not binding.turn_id or key not in self.bindings):
                expected = binding if binding.turn_id else PoolBinding(
                    binding.pool_instance_id, lease_id=lease, generation=generation,
                )
                return read_stop(self.config, *supplied, expected, lambda _: False)
        if not binding.thread_id or not binding.turn_id:
            return unknown
        receipt = self.bindings.get(key)
        confirmed = (isinstance(receipt, StoppedTurn) and receipt.binding == binding
                     and (not identity or supplied == (receipt.request_id, receipt.attempt_id)))
        return StopConfirmation(confirmed, "stopped" if confirmed else "stop_unconfirmed",
                                binding.pool_instance_id, binding.thread_id, binding.turn_id)
