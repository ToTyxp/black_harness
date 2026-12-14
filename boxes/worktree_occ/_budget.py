"""Frozen branch limits and recoverable per-generation worker attempts."""

from contextlib import ExitStack, contextmanager
from dataclasses import asdict
from math import isfinite
from time import time

from contracts.runner_contract import AUTO_ESCALATE_MAX_EFFORT, WORKER_REASONING_EFFORTS, BudgetEnvelope
from vocab import BbxError

from ._state import file_lock


def validate(contract):
    model = contract.frozen_model
    if model is not None and (not isinstance(model, str) or not model.strip() or model.strip() != model):
        raise ValueError("Invalid frozen_model")
    if contract.max_effort is not None and contract.max_effort not in WORKER_REASONING_EFFORTS:
        raise ValueError("Invalid max_effort")
    for limit in (contract.max_attempts, contract.max_parallel):
        if limit is not None and (type(limit) is not int or limit < 1):
            raise ValueError("Attempt and parallel limits must be positive integers")
    deadline = contract.deadline_ts
    if deadline is not None and (type(deadline) not in (int, float) or not isfinite(deadline) or deadline <= 0):
        raise ValueError("Invalid deadline_ts")
    return contract


def envelope(run, item, model, effort, requested, contract):
    limits = run["branch_contract"]
    for key in ("frozen_model", "max_effort", "max_attempts", "max_parallel", "deadline_ts"):
        if limits[key] != getattr(contract, key):
            raise BbxError("budget", "BRANCH_BUDGET_CHANGED", run["target_ref"])
    frozen = limits["frozen_model"]
    cap = limits["max_effort"] or AUTO_ESCALATE_MAX_EFFORT
    deadline = limits["deadline_ts"]
    maximum = limits["max_attempts"]
    used = item["attempts_used"]
    if frozen and model is not None and model != frozen:
        raise BbxError("budget", "BUDGET_MODEL_MISMATCH", model)
    if WORKER_REASONING_EFFORTS.index(effort) > WORKER_REASONING_EFFORTS.index(cap):
        raise BbxError("budget", "BUDGET_EFFORT_EXCEEDED", effort)
    if deadline is not None and time() >= deadline:
        raise BbxError("budget", "BUDGET_DEADLINE_EXCEEDED")
    if maximum is not None and used >= maximum:
        raise BbxError("budget", "BUDGET_ATTEMPTS_EXHAUSTED")
    scope = f"{run['instance_id']}:{run['run_id']}:{item['slice_id']}:{item['generation']}"
    return BudgetEnvelope(frozen or model, cap, maximum or requested, limits["max_parallel"] or len(run["slices"]),
                          deadline, f"{scope}:{len(item['rounds']) + 1}")


@contextmanager
def slot(state, run):
    """Enforce the branch ceiling across independent run_slice and batch callers."""
    limit = run["branch_contract"]["max_parallel"]
    with ExitStack() as stack:
        if limit is not None:
            directory = state.subdir("slots", create=True)
            for number in range(limit):
                try:
                    stack.enter_context(file_lock(directory / f"{run['instance_id']}.{number}", blocking=False))
                    break
                except BbxError as exc:
                    if exc.code != "SLICE_LOCK_BUSY":
                        raise
            else:
                raise BbxError("budget", "BUDGET_PARALLEL_EXCEEDED")
        yield


def reserve(item, attempt, budget):
    # A crash after the durable reservation counts as an unknown execution.
    item["attempts_used"] += 1
    attempt.update(generation=item["generation"], attempt_no=item["attempts_used"],
                   budget=asdict(budget), attempt_state="reserved")


def settle(item, attempt):
    if attempt.get("attempt_state") != "reserved":
        return
    turn = attempt.get("turn", {})
    started = turn.get("metrics", {}).get("turn_started")
    if not turn.get("ok") and (started is False or started is None and turn.get("phase") in ("preflight", "budget")):
        item["attempts_used"] -= 1
        attempt["attempt_state"] = "rejected"
    else:
        attempt["attempt_state"] = "consumed"
