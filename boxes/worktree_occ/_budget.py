"""Frozen branch limits and recoverable per-slice worker attempts."""

from dataclasses import asdict, replace
import os
from time import monotonic, time

from contracts.policies.model_policy import AUTO_ESCALATE_MAX_EFFORT, WORKER_REASONING_EFFORTS, resolve_role_turn_policy
from contracts.ports.runner_contract import BudgetEnvelope, TurnResult, next_attempt_id
from contracts.ports.worktree_contract import (
    AUTO_HEALABLE_REASONS, F3_MAX_PARALLEL_SLOTS, BranchContract, WorkerBudgetPort, WorkerEvents,
)
from vocab import BbxError

from . import _lease_state as leases
from ._spec import latest


def check_budget(contract: BranchContract, model: str | None, effort: str | None, attempts: int) -> None:
    try:
        policy = resolve_role_turn_policy("worker", model=model, effort=effort)
    except ValueError as exc:
        raise BbxError("budget", "BUDGET_REJECTED", str(exc), exit_code=2) from exc
    # Only an explicit effort is known before loading the slice specification.
    levels = policy.allowed_efforts
    if (attempts < 1 or (contract.max_attempts is not None and attempts > contract.max_attempts)
            or (contract.deadline_ts is not None and time() >= contract.deadline_ts)
            or (model and contract.frozen_model and model != contract.frozen_model)
            or (effort and contract.max_effort and levels.index(policy.effort) > levels.index(contract.max_effort))):
        raise BbxError("budget", "BUDGET_REJECTED", exit_code=2)


def check_dispatch(run, item, contract, *, deterministic, model=None, effort=None):
    """Only worker attempts are waived for deterministic dispatch."""
    limits = run["branch_contract"]
    for key in ("frozen_model", "max_effort", "max_attempts", "max_parallel", "deadline_ts"):
        if limits[key] != getattr(contract, key):
            raise BbxError("budget", "BRANCH_BUDGET_CHANGED", run["target_ref"])
    frozen = limits["frozen_model"]
    cap = limits["max_effort"] or AUTO_ESCALATE_MAX_EFFORT
    if frozen and model is not None and model != frozen:
        raise BbxError("budget", "BUDGET_MODEL_MISMATCH", model)
    if effort is not None and WORKER_REASONING_EFFORTS.index(effort) > WORKER_REASONING_EFFORTS.index(cap):
        raise BbxError("budget", "BUDGET_EFFORT_EXCEEDED", effort)
    deadline, maximum = limits["deadline_ts"], limits["max_attempts"]
    if deadline is not None and time() >= deadline:
        raise BbxError("budget", "BUDGET_DEADLINE_EXCEEDED")
    if not deterministic and maximum is not None and item["attempts_used"] >= maximum:
        raise BbxError("budget", "BUDGET_ATTEMPTS_EXHAUSTED")
    return limits, cap


def envelope(run, item, model, effort, requested, contract, *, deterministic=False):
    limits, cap = check_dispatch(run, item, contract, deterministic=deterministic, model=model, effort=effort)
    frozen = limits["frozen_model"]
    deadline = limits["deadline_ts"]
    maximum = limits["max_attempts"]
    used = item["attempts_used"]
    scope = f"{run['instance_id']}:{run['run_id']}:{item['slice_id']}:{item['generation']}"
    remaining = min(requested, maximum - used) if maximum is not None and not deterministic else requested
    parallel = min(limits["max_parallel"] or F3_MAX_PARALLEL_SLOTS, F3_MAX_PARALLEL_SLOTS)
    return BudgetEnvelope(frozen or model, cap, remaining, parallel,
                          deadline, f"{scope}:{len(item['rounds']) + 1}")


def _active(attempt):
    if not attempt or attempt["state"] != "started" or not (pid := attempt.get("owner_pid")):
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def require_idle(item):
    if _active(latest(item)):
        raise BbxError("lock", "SLICE_LOCK_BUSY", item["slice_id"])


def parallel_limit_reached(state, run, count=1):
    """Queued reservations and uncertain starts occupy the same slots as live workers."""
    limit = run["branch_contract"]["max_parallel"]
    if limit is None:
        return False
    active = sum(row.state in ("ACTIVE", "UNKNOWN") for row in leases.open_for(state, run["target_ref"]))
    return active + count > limit


def preflight(events, repo, key):
    try:
        if events and not events.preflight(str(repo), key):
            raise BbxError("ledger", "LEDGER_WRITE_FAILED")
    except (BbxError, OSError) as exc:
        raise BbxError("ledger", "LEDGER_WRITE_FAILED") from exc


def prepare(item, attempt, budget):
    attempt.update(generation=item["generation"], attempt_no=item["attempts_used"] + 1,
                   budget=asdict(budget), attempt_state="pending", attempt_states={}, context_attempt_states={})


def context_id(base, number):
    return f"{base}:ctx{number}"


def all_attempt_states(attempt):
    """Read every authorization, including continuations outside the logical budget."""
    return attempt.get("attempt_states", {}) | attempt.get("context_attempt_states", {})


def set_attempt_state(attempt, key, value):
    states = attempt["attempt_states"]
    if key not in states:
        states = attempt["context_attempt_states"]
    states[key] = value


def authorizations(attempt):
    """Recover dispatch order independently of snapshot key sorting."""
    base = attempt["budget"]["attempt_id"]
    count = attempt.get("context_rounds", 0)
    tiers = len(attempt["attempt_states"])
    return ([next_attempt_id(base, i) for i in range(tiers)]
            + [context_id(base, i + 1) for i in range(count)])


def charged(attempt):
    return sum(value != "unused" for value in attempt["attempt_states"].values())


def update_usage(item, attempt):
    """Recompute from the round's starting balance so repeated saves are idempotent."""
    if attempt["dispatch_kind"] != "worker":
        return
    used = charged(attempt)
    item["attempts_used"] = attempt["attempt_no"] - 1 + used
    if "turn" in attempt:
        # Interrupted authorizations without a final report remain charged.
        for key, value in all_attempt_states(attempt).items():
            if value == "authorized":
                set_attempt_state(attempt, key, "unknown")
        attempt["attempt_state"] = "consumed" if used else "rejected"
    elif used:
        attempt["attempt_state"] = "reserved"
    else:
        attempt["attempt_state"] = "rejected"


class WorkerBudget(WorkerBudgetPort):
    """Each reservation reloads and saves the active round in a short slice transaction."""

    def __init__(self, repo, attempt, save, events: WorkerEvents | None):
        self.repo = str(repo)
        self.budget = BudgetEnvelope(**attempt["budget"])
        self.states = attempt["attempt_states"]
        self.preflight_reserved = attempt.get("preflight_reserved", False)
        self.save = save
        self.events = events
        self.started = monotonic()
        self.failure = None
        self.confirmation_failed = False
        self.closed = False

    def reserve_attempt(self, previous: str | None = None) -> str:
        if (self.closed or self.failure or previous != next(reversed(self.states), None)
                or len(self.states) >= self.budget.max_attempts):
            raise BbxError("budget", "BUDGET_REJECTED")
        key = self.budget.attempt_id
        if previous is not None:
            # A tier retry also proves the preceding attempt ran.
            self.states[previous] = "started"
            key = next_attempt_id(key, len(self.states))
        try:
            if previous is not None or not self.preflight_reserved:
                preflight(self.events, self.repo, key)
        except BbxError as exc:
            self.failure = exc
            raise

        self.states[key] = "authorized"
        try:
            self.save()
        except OSError as exc:
            # The rename may have succeeded before directory fsync failed. No ID
            # has been handed to the runner, so explicitly revoke it on disk.
            self.failure = BbxError("budget", "BUDGET_WRITE_FAILED")
            self.states[key] = "unused"
            try:
                self.save()
            except OSError as rollback:
                raise self.failure from rollback
            raise self.failure from exc
        return key

    def confirm_start(self, attempt_id: str) -> None:
        if self.closed or self.states.get(attempt_id) != "authorized":
            raise ValueError("Unexpected worker start confirmation")
        self.states[attempt_id] = "started"
        try:
            self.save()
        except OSError as exc:
            self.confirmation_failed = True
            self.failure = BbxError("budget", "BUDGET_WRITE_FAILED")
            raise self.failure from exc

    def settle(self, turn: TurnResult) -> TurnResult:
        self.closed = True
        if self.failure:
            turn = replace(turn, ok=False, exit_code=1, reason=self.failure.code, phase=self.failure.phase,
                           start_unknown=turn.start_unknown or self.confirmation_failed)
        for key, value in self.states.items():
            if value != "authorized":
                continue
            started = turn.metrics.get("turn_started", turn.ok or turn.reason in AUTO_HEALABLE_REASONS)
            if key in turn.started_attempt_ids or started:
                self.states[key] = "started"
            else:
                self.states[key] = "unknown" if turn.start_unknown or turn.stop_unconfirmed else "unused"
        reserved = list(self.states)
        turn = replace(turn, metrics={
            **turn.metrics, "authorized_attempt_ids": reserved,
            "started_attempt_ids": [key for key in reserved if self.states[key] == "started"],
            "unknown_attempt_ids": [key for key in reserved if self.states[key] == "unknown"],
        })
        if self.events and (reserved or self.preflight_reserved):
            for key in reserved[:-1]:
                self.events.finish(self.repo, TurnResult(False, 1, reason="tier_retry"), self.started, key)
            # Submit reserves the first event before context packing can authorize a turn.
            key = reserved[-1] if reserved else self.budget.attempt_id
            event = self.events.finish(self.repo, turn, self.started, key)
            turn = replace(turn, preflight_event_id=turn.preflight_event_id or event or None)
        return turn
