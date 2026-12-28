"""Warm pool slot admission, lease control and turn finalization."""

import asyncio
from dataclasses import dataclass, field
import logging
import math
from pathlib import Path
import time

from contracts.policies.model_policy import DETACH_TIMEOUT_SEC
from contracts.ports.runner_contract import AttemptIdentity, BudgetEnvelope, PoolBinding, StopConfirmation
from vocab.protocol import TEMP_FAILURE_EXIT_CODE

from ._stops import has_record, read_stop, record_unstarted, remove_start
from .turn import Turn
from .wire import valid_lease


@dataclass(frozen=True)
class StoppedTurn:
    binding: PoolBinding
    request_id: str | None
    attempt_id: str | None

    def matches(self, identity: AttemptIdentity) -> bool:
        return (self.request_id, self.attempt_id) == (identity.request_id, identity.attempt_id)

    def can_forget(self, config: Path) -> bool:
        # A leased ticket's only stop proof must survive the next turn on that lease.
        return (not self.request_id or not self.attempt_id
                or read_stop(config, self.request_id, self.attempt_id, self.binding, lambda _: False).confirmed)


@dataclass(frozen=True)
class UnstartedTurn:
    """A replay fence until the issuing pool's receipt is durable."""

    identity: AttemptIdentity
    pool_instance_id: str

    def mark_unconfirmed(self, config: Path, result: dict) -> None:
        result.update(start_unknown=True, stop_unconfirmed=True, can_retry_salvage=False)
        # A failed write may follow an atomic rename or leave a provisional start.
        # Keep the issuing pool on the in-memory fence even when OCC must check absence.
        try:
            if has_record(config, self.identity):
                return
        except OSError:
            logging.exception("Cannot check evidence for attempt %s", self.identity.attempt_id)
        result["pool_instance_id"] = None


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

    def _persist_unstarted(self, entry: UnstartedTurn) -> StopConfirmation:
        identity = entry.identity
        key = identity.lease_id, identity.generation
        retry = self.bindings.get(key) is entry
        self.bindings[key] = entry
        try:
            proof = record_unstarted(self.config, identity, entry.pool_instance_id)
            remove_start(self.config, identity)
        except OSError:
            logging.exception("Cannot persist unstarted attempt %s", identity.attempt_id)
            if not retry:
                self._begin_draining()
            return StopConfirmation(False, "stop_unconfirmed")
        del self.bindings[key]
        return proof

    def _withdraw(self, pending: PendingTurn, reason="turn_cancelled") -> StopConfirmation:
        # A grant may already be ready while its owner is still waiting to resume.
        pending.revoked.set_result((reason, self.pool_instance_id))
        try:
            if pending.identity is None:
                return StopConfirmation(False, "binding_unknown")
            return self._persist_unstarted(UnstartedTurn(pending.identity, self.pool_instance_id))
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
        reason, pool = pending.revoked.result()
        return dict(status=130 if reason == "turn_cancelled" else TEMP_FAILURE_EXIT_CODE,
                    reason=reason, started_attempt_ids=[], pool_instance_id=pool,
                    start_unknown=False)

    async def _turn_control(self, request: dict) -> StopConfirmation:
        key = request.get("lease_id"), request.get("generation")
        mismatch = StopConfirmation(False, "binding_mismatch")
        if not valid_lease(*key):
            return mismatch
        identity = None
        if "request_id" in request or "attempt_id" in request:
            try:
                identity = AttemptIdentity(request.get("request_id"), request.get("attempt_id"), *key)
            except ValueError:
                return mismatch
        entry = self.bindings.get(key)
        unbound = request.get("thread_id") is None and request.get("turn_id") is None
        can_withdraw = request["action"] == "interrupt" and identity is not None and unbound
        allow_fence = request.get("allow_unstarted_fence") is True
        # Abort may reach the pool between a completed turn and dispatch of its successor.
        if (can_withdraw and allow_fence and isinstance(entry, StoppedTurn)
                and not entry.matches(identity) and entry.can_forget(self.config)):
            entry = None
        pool = request.get("pool_instance_id")
        if pool is None and (not can_withdraw or isinstance(entry, StoppedTurn)):
            return mismatch
        if isinstance(entry, (Turn, StoppedTurn)):
            return await self._control_bound(request, entry, identity, can_withdraw)
        expected = entry.pool_instance_id if isinstance(entry, UnstartedTurn) else self.pool_instance_id
        if pool not in (None, expected) or not can_withdraw:
            return mismatch
        return self._control_unstarted(entry, identity, allow_fence)

    def _control_unstarted(
        self, entry: PendingTurn | UnstartedTurn | None, identity: AttemptIdentity, allow_fence: bool,
    ) -> StopConfirmation:
        # No await between checking admission and fencing a late dispatch.
        if entry is None:
            if not allow_fence or has_record(self.config, identity):
                return StopConfirmation(False, "binding_unknown")
            return self._persist_unstarted(UnstartedTurn(identity, self.pool_instance_id))
        if entry.identity != identity:
            return StopConfirmation(False, "binding_mismatch")
        if isinstance(entry, UnstartedTurn):
            return self._persist_unstarted(entry)
        if entry.withdrawn:
            return StopConfirmation(False, "binding_mismatch")
        return self._withdraw(entry)

    async def _control_bound(
        self, request: dict, entry: Turn | StoppedTurn, identity: AttemptIdentity | None, can_withdraw: bool,
    ) -> StopConfirmation:
        if isinstance(entry, StoppedTurn):
            binding, request_id = entry.binding, entry.request_id
        else:
            binding, request_id = entry.binding(), entry.request.get("request_id")
        if (request.get("pool_instance_id") not in (None, binding.pool_instance_id)
                or request.get("thread_id") not in (None, binding.thread_id)
                or request.get("turn_id") not in (None, binding.turn_id)
                or identity and (identity.request_id, identity.attempt_id) != (request_id, entry.attempt_id)):
            return StopConfirmation(False, "binding_mismatch")
        if isinstance(entry, Turn) and request["action"] == "interrupt":
            if not binding.turn_id and not can_withdraw:
                return StopConfirmation(False, "binding_unknown")
            return await self._interrupt_bound(entry, identity)
        return self._confirm_bound(binding, identity)

    async def _interrupt_bound(self, turn: Turn, identity: AttemptIdentity | None) -> StopConfirmation:
        task = self.turns[turn]
        if not task.cancelling():
            task.cancel()
        try:
            await asyncio.wait_for(turn.final_settled.wait(), DETACH_TIMEOUT_SEC)
        except TimeoutError:
            return StopConfirmation(False, "stop_unconfirmed")
        binding = turn.binding()
        key = binding.lease_id, binding.generation
        if isinstance(self.bindings.get(key), UnstartedTurn):
            return StopConfirmation(False, "stop_unconfirmed")
        if identity and (not binding.turn_id or key not in self.bindings):
            expected = binding if binding.turn_id else PoolBinding(
                binding.pool_instance_id, lease_id=binding.lease_id, generation=binding.generation,
            )
            return read_stop(self.config, identity.request_id, identity.attempt_id, expected, lambda _: False)
        return self._confirm_bound(binding, identity)

    def _confirm_bound(self, binding: PoolBinding, identity: AttemptIdentity | None) -> StopConfirmation:
        if not binding.thread_id or not binding.turn_id:
            return StopConfirmation(False, "binding_unknown")
        receipt = self.bindings.get((binding.lease_id, binding.generation))
        confirmed = (isinstance(receipt, StoppedTurn) and receipt.binding == binding
                     and (not identity or receipt.matches(identity)))
        return StopConfirmation(confirmed, "stopped" if confirmed else "stop_unconfirmed",
                                binding.pool_instance_id, binding.thread_id, binding.turn_id)
