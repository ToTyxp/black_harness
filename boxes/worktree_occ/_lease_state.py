"""Lease invariants shared by dispatch, recovery, review and publication.

The run snapshot is the WAL. A single rename publishes the entire request,
its tickets, reservations and scopes. No secondary index can release a scope.
"""

from dataclasses import asdict, is_dataclass, replace
from hashlib import sha256
import os
from time import time
from uuid import uuid4

from contracts.primitives.json_strict import dumps_bytes_strict
from contracts.ports.worktree_contract import OPEN_LEASE_STATES, RUN_LOCKS_SUBDIR, ReadPin, ScopeLease
from vocab import BbxError

from .hooks.rules import fold, matches


def _digest_value(value):
    if is_dataclass(value):
        return asdict(value)
    if isinstance(value, dict):
        return {key: _digest_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_digest_value(item) for item in value]
    return value


def digest(value):
    return sha256(dumps_bytes_strict(_digest_value(value), sort_keys=True, separators=(",", ":"))).hexdigest()


def patterns_overlap(left, right):
    """Disprove intersection at a fixed path component, never by listing files."""
    for a, b in zip(fold(left).split("/"), fold(right).split("/")):
        if "**" in (a, b):
            return True
        if a == b:
            continue
        if not any(c in a for c in "*?["):
            if not matches(a, b):
                return False
        elif not any(c in b for c in "*?["):
            if not matches(b, a):
                return False
        else:
            for x, y in zip(a, b):
                if x in "*?[" or y in "*?[":
                    break
                if x != y:
                    return False
    # A file and a descendant also compete for the directory entry.
    return True


def check_scope(scope, occupied):
    for pattern in scope:
        for other in occupied:
            if patterns_overlap(pattern, other):
                raise BbxError("lease", "SCOPE_CONFLICT", f"{pattern} overlaps {other}")


def new_lease(run, item, request_id, attempt_id, pins=()):
    now = time()
    lease = ScopeLease(
        uuid4().hex, request_id, run["target_ref"].removeprefix("refs/heads/"), run["instance_id"],
        run["run_id"], item["slice_id"], item["generation"], "ACTIVE",
        tuple(item["spec"]["scope"]["allowed"]), tuple(pins), attempt_id, now, now, job_pid=os.getpid(),
    )
    item["lease"] = asdict(lease)
    return item["lease"]


def transition(row, state, detail="", **fields):
    row.update(state=state, detail=detail, updated_ts=time(), **fields)


def projected(row, *, check_pid=True):
    lease = ScopeLease(**{**row, "write_scope": tuple(row["write_scope"]),
                          "read_pins": tuple(ReadPin(**pin) for pin in row["read_pins"])})
    if check_pid and lease.state == "ACTIVE":
        try:
            if not lease.job_pid:
                raise ProcessLookupError
            os.kill(lease.job_pid, 0)
        except ProcessLookupError:
            return replace(lease, state="UNKNOWN", detail="JOB_HOST_LOST")
        except PermissionError:
            pass
    return lease


def open_in_run(run):
    for item in run["slices"].values():
        if (row := item.get("lease")) and row["state"] in OPEN_LEASE_STATES:
            yield projected(row)
    for row in run.get("publication_leases", ()):
        yield projected(row)


def runs(state):
    # DelegationLease alone owns the reservation in delegation-aware readers.
    return (run for run in state.records(RUN_LOCKS_SUBDIR) if run.get("delegation_sentinel") is not True)


def open_for(state, target):
    return tuple(row for run in runs(state) if run["target_ref"] == target for row in open_in_run(run))


def require_clear(state, target, phase, *, exclude_delegation=None):
    from . import _delegations

    if open_for(state, target) or _delegations.active_scopes(state, target, exclude_delegation):
        raise BbxError(phase, "OPEN_LEASES", target)


def require_available(state, run, scope, *, exclude=None):
    from . import _delegations

    _delegations.require_active_branch(state, run["target_ref"], run=run, scope=scope)
    check_scope(scope, _delegations.active_scopes(state, run["target_ref"]))
    for lease in open_for(state, run["target_ref"]):
        if lease.lease_id != exclude:
            check_scope(scope, lease.write_scope)


def require_owner(run, item, lease_id, expected="ACTIVE"):
    row = item.get("lease")
    if (not row or row["lease_id"] != lease_id or row["state"] != expected
            or row["instance_id"] != run["instance_id"] or row["generation"] != item["generation"]
            or row["run_id"] != run["run_id"] or row["slice_id"] != item["slice_id"]
            or row["branch"] != run["target_ref"].removeprefix("refs/heads/")
            or list(row["write_scope"]) != item["spec"]["scope"]["allowed"]):
        raise BbxError("lease", "LEASE_MISMATCH", item["slice_id"])
    if "request" in run and "recovery" not in item:
        request = run["request"]
        ticket = next((t for t in request["receipt"]["tickets"] if t["lease_id"] == lease_id), None)
        if (not ticket or request["request_id"] != row["request_id"]
                or any(row[key] != ticket.get(key) or row[key] != ticket["binding"].get(key) for key in (
                    "request_id", "lease_id", "instance_id", "run_id", "slice_id", "generation", "attempt_id",
                ))):
            raise BbxError("lease", "LEASE_MISMATCH", item["slice_id"])
    return row


def prepare_manual(run, item):
    """Retire only a settled escalation. The original request and tickets stay immutable."""
    row = item.get("lease")
    if "reservation" in item:
        if not row or row["state"] != "ESCALATED":
            raise BbxError("lease", "LEASE_REQUIRED", run["run_id"])
        require_owner(run, item, row["lease_id"], "ESCALATED")
        item["workspace_generation"] = item["generation"]
        item["recovery"] = item.pop("lease")
        del item["reservation"], item["preflight_reserved"], item["reserved_effort"]
    elif (row and row["state"] in OPEN_LEASE_STATES) or ("request" in run and "recovery" not in item):
        raise BbxError("lease", "LEASE_REQUIRED", run["run_id"])


def require_manual_publication(run):
    if run.get("delegation_sentinel") is True:
        raise BbxError("state", "RUN_NOT_FOUND", run["run_id"])
    if "request" in run and (
        not any("recovery" in item for item in run["slices"].values())
        or any(item.get("lease", {}).get("state") in OPEN_LEASE_STATES for item in run["slices"].values())
    ):
        raise BbxError("lease", "LEASE_REQUIRED", run["run_id"])


def check_publication(state, run):
    """Reacquire write scopes under policy_lock for the staged batch CAS."""
    from . import _delegations

    _delegations.require_active_branch(state, run["target_ref"], run=run)
    require_manual_publication(run)
    prior = (run.get("partial_landed") or {}).get("slice_heads", {})
    owned = {row["lease_id"] for row in run.get("publication_leases", ())}
    occupied = [pattern for lease in open_for(state, run["target_ref"]) if lease.lease_id not in owned
                for pattern in lease.write_scope]
    reservations = {}
    occupied.extend(_delegations.active_scopes(state, run["target_ref"]))
    for sid, item in run["slices"].items():
        if not item["staged_oid"] or sid in prior:
            continue
        if "request" in run and "recovery" not in item:
            raise BbxError("lease", "LEASE_REQUIRED", sid)
        attempt = next((r for r in item["rounds"] if r["round_id"] == item["staged_round_id"]), None)
        if not attempt or not attempt.get("lease_id") or attempt.get("generation") != item["generation"]:
            raise BbxError("lease", "LEASE_REQUIRED", sid)
        scope = attempt["spec"]["scope"]["allowed"]
        _delegations.require_active_branch(state, run["target_ref"], run=run, scope=scope)
        check_scope(scope, occupied)
        reservations[sid] = ScopeLease(
            attempt["lease_id"], run["run_id"], run["target_ref"].removeprefix("refs/heads/"),
            run["instance_id"], run["run_id"], sid, item["generation"], "SUBMITTED", tuple(scope),
            attempt_id=attempt.get("budget", {}).get("attempt_id", ""), candidate_oid=item["staged_oid"],
        )
    if pending := run["pending_landing"]:
        expected = {sid: row for sid, row in reservations.items() if sid in pending["slice_heads"]}
        if not expected or expected != {row["slice_id"]: projected(row) for row in run.get("publication_leases", ())}:
            raise BbxError("lease", "LEASE_MISMATCH", run["run_id"])
    return reservations


def bind(row, pool, thread, turn):
    for key, value in (("pool_instance_id", pool), ("thread_id", thread), ("turn_id", turn)):
        if value:
            if row[key] and row[key] != value:
                raise BbxError("lease", "POOL_BINDING_MISMATCH", key)
            row[key] = value


def pool_lost(state, pool, origin):
    with state.policy_lock():
        for run in runs(state):
            affected = [row for item in run["slices"].values() if (row := item.get("lease"))
                        and (row["pool_instance_id"] == pool or row["lease_id"] == origin)
                        and row["state"] == "ACTIVE"]
            if affected:
                with state.run_lock(run["run_id"]):
                    for row in sorted(affected, key=lambda entry: entry["slice_id"]):
                        with state.slice_lock(run["run_id"], row["slice_id"]):
                            if row["lease_id"] == origin and not row["pool_instance_id"]:
                                row["pool_instance_id"] = pool
                            transition(row, "UNKNOWN", "POOL_EXITED")
                    state.save_run(run)


def result_unknown(turn):
    # A lost client connection after acknowledgement has no terminal pool reply.
    return (turn["start_unknown"] or turn["pool_exited"]
            or (turn["reason"] in ("pool_unavailable", "turn_cancelled")
                and bool(turn["metrics"].get("started_attempt_ids"))))


def finish(item, attempt):
    row = item["lease"]
    turn = attempt["turn"]
    bind(row, turn.get("pool_instance_id"), turn["session_id"], turn.get("turn_id"))
    if result_unknown(turn):
        transition(row, "UNKNOWN", attempt["reason"])
    elif "reservation" not in item:
        # The synchronous round relinquishes its scope. Publication rechecks
        # the generation and acquires the staged scopes in the CAS transaction.
        del item["lease"]
    elif attempt["ok"]:
        transition(row, "SUBMITTED", candidate_oid=attempt["pinned_oid"],
                   manifest_sha256=digest(turn["deliverables"]))
    else:
        transition(row, "ESCALATED", attempt["reason"])
