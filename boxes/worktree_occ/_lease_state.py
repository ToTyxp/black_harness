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
from contracts.ports.worktree_contract import OPEN_LEASE_STATES, ReadPin, ScopeLease, SliceSpec
from contracts.primitives.path_rules import Scope, compile_scope, write_scopes_overlap
from vocab import LEASES_SUBDIR, BbxError, parse_run_id, parse_slice_id, short_branch_name

from . import _locators, _records, _state
from ._spec import _spec_dict, latest, pending_rebase


def _digest_value(value):
    if isinstance(value, SliceSpec):
        return _spec_dict(value)
    if is_dataclass(value):
        return asdict(value)
    if isinstance(value, dict):
        return {key: _digest_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_digest_value(item) for item in value]
    return value


def digest(value):
    return sha256(dumps_bytes_strict(_digest_value(value), sort_keys=True, separators=(",", ":"))).hexdigest()


def _compile(patterns) -> Scope:
    try:
        return compile_scope(patterns)
    except ValueError as exc:
        raise BbxError("lease", "INVALID_SCOPE", str(exc)) from exc


def _overlap(left: Scope, right: Scope):
    try:
        return write_scopes_overlap(left, right)
    except ValueError as exc:
        raise BbxError("lease", "INVALID_SCOPE", str(exc)) from exc


def scope_conflict(scope, occupied):
    return _overlap(_compile(scope), _compile(occupied))


def check_scope(patterns, occupied: list[Scope]) -> Scope:
    scope = _compile(patterns)
    for other in occupied:
        if witness := _overlap(scope, other):
            raise BbxError("lease", "SCOPE_CONFLICT", witness)
    return scope


def context_locators(config):
    return _locators.scan(config)


def retire_settled(config, item, attempt):
    state = item.get("lease", {}).get("state")
    if state in ("ACTIVE", "UNKNOWN"):
        return
    if attempt.get("context_rounds") or state == "ABORTED" and attempt.get("attempt_states"):
        _locators.forget(config, attempt["lease_id"])


def rollback_attempt(config, state, locator):
    run = state.run(locator.run_id)
    key = locator.lease_id
    attempt = _locators.validate(config, state, run, locator, state.primary)
    item = run["slices"][locator.slice_id]
    row = item.get("lease")
    if not row or row["lease_id"] != key or row["state"] not in ("ACTIVE", "UNKNOWN"):
        _locators.forget(config, key)
        return None
    require_owner(run, item, key, row["state"])
    # The first locator precedes the snapshot authorizing the continuation.
    # In that window the snapshot still binds the parent turn.
    if (attempt != latest(item) or attempt["generation"] != row["generation"]
            or not attempt.get("attempt_states") or attempt["budget"]["attempt_id"] != row["attempt_id"]
            or len(attempt.get("context_attempt_states", {})) != attempt.get("context_rounds", 0)
            or not attempt.get("context_rounds") and not all(
                row[field] for field in ("pool_instance_id", "thread_id", "turn_id"))):
        raise BbxError("rollback", "CONTEXT_LEASE_PENDING", f"CONTEXT_LEASE_PENDING {key}")
    return row, attempt


def save_run(state, run):
    state.save_run(run)
    return project_leases(state, run)


def project_leases(state, run) -> str | None:
    """A disposable index failure cannot invalidate a committed run or its tickets."""
    try:
        _write_lease_index(state, run)
    except BbxError as exc:
        return exc.code
    except OSError as exc:
        return type(exc).__name__
    return None


def _write_lease_index(state, run):
    active = {lease.slice_id: lease for lease in open_in_run(run)}
    root = state.subdir(LEASES_SUBDIR, create=bool(active))
    run_id = parse_run_id(run["run_id"])
    for sid in run["slices"]:
        path = root / f"{run_id}+{parse_slice_id(sid)}.json"
        if sid in active:
            row = active[sid]
            data = {key: getattr(row, key) for key in (
                "lease_id", "state", "branch", "run_id", "slice_id", "generation",
            )}
            try:
                if _state.read_json(path) == data:
                    continue
            except BbxError:
                # A malformed projection has no authority over the lease.
                pass
            _state.write_json(path, data)
        elif path.exists():
            path.unlink()
            _state.sync_directory(root)


def new_lease(run, item, request_id, attempt_id, pins=()):
    now = time()
    lease = ScopeLease(
        uuid4().hex, request_id, short_branch_name(run["target_ref"]), run["instance_id"],
        run["run_id"], item["slice_id"], item["generation"], "ACTIVE",
        tuple(item["spec"]["scope"]["allowed"]), tuple(pins), attempt_id, now, now, job_pid=os.getpid(),
    )
    item["lease"] = asdict(lease)
    return item["lease"]


def transition(row, state, detail="", **fields):
    row.update(state=state, detail=detail, updated_ts=time(), **fields)


def is_valid_pid(pid):
    return type(pid) is int and 0 < pid <= 2**31 - 1


def _host_alive(pid):
    """An unrepresentable PID proves neither liveness nor exit."""
    if not is_valid_pid(pid):
        return None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OverflowError:
        return None
    return True


def projected(row, *, check_pid=True):
    lease = ScopeLease(**{**row, "write_scope": tuple(row["write_scope"]),
                          "read_pins": tuple(ReadPin(**pin) for pin in row["read_pins"])})
    if check_pid and lease.state == "ACTIVE" and not _host_alive(lease.job_pid):
        return replace(lease, state="UNKNOWN", detail="JOB_HOST_LOST")
    return lease


def open_in_run(run):
    anchor = _group_anchor(run, run.get("pending_f3_landing"))
    for sid, item in run["slices"].items():
        row = anchor if anchor and anchor["slice_id"] == sid else item.get("lease")
        if row and row["state"] in OPEN_LEASE_STATES:
            yield projected(row)
    for row in run.get("publication_leases", ()):
        yield projected(row)


def runs(state):
    return [run for _, run in state.iter_runs_with_mtime()]


def lease_binding(row):
    return {key: row[key] for key in ("request_id", "lease_id", "generation", "instance_id", "run_id",
                                      "slice_id", "attempt_id", "pool_instance_id", "thread_id", "turn_id")}


def host_exited(pid):
    try:
        return _host_alive(pid) is False
    except OSError:
        return False


def open_for(state, target):
    return tuple(row for run in state.hot_runs() if run["target_ref"] == target for row in open_in_run(run))


def locate_lease(state, lease_id, target=None):
    for run in state.hot_runs():
        if target is not None and run["target_ref"] != target:
            continue
        for sid, item in run["slices"].items():
            if (row := item.get("lease")) and row["lease_id"] == lease_id:
                return run["run_id"], sid
        if (_state.pending_landing(run) or {}).get("mode") == "absorb_group":
            for row in run.get("publication_leases", ()):
                if row["lease_id"] == lease_id:
                    return run["run_id"], row["slice_id"]
    raise BbxError("lease", "LEASE_NOT_FOUND", str(lease_id))


def absorption_journal(run):
    pending = _state.pending_landing(run)
    if pending:
        return pending if "lease_id" in pending or pending.get("mode") == "absorb_group" else None
    partial = run.get("partial_landed") or {}
    if "lease_id" in partial and "first_failure" in partial:
        return partial
    return None


def _group_anchor(run, pending):
    if not pending or pending.get("mode") != "absorb_group":
        return None
    anchor = pending.get("anchor_lease")
    if anchor is not None:
        sid = anchor["slice_id"]
        slot = run["slices"].get(sid, {}).get("lease")
        if (not slot or slot.get("state") != "UNKNOWN" or slot.get("lease_id") != anchor["lease_id"]
                or anchor["state"] != "SUBMITTED"):
            raise BbxError("lease", "LEASE_MISMATCH", sid)
    return anchor


def group_rows(run, pending=None):
    anchor = _group_anchor(run, pending or run.get("pending_f3_landing"))
    rows = run.get("publication_leases", ())
    return [anchor, *rows] if anchor is not None else list(rows)


def unreported(item, row):
    if row["state"] == "ABSORBED":
        if "reported" in item:
            return item["reported"] is False
        # A single-ticket wait delivers its receipt at absorption. Groups can leave siblings.
        return bool((latest(item) or {}).get("group_lease_ids"))
    return row["state"] == "ESCALATED" and not item.get("reported")


def pending_leases(state, target, instance_id, wanted):
    """Reconcile matching runs first, then drain settled receipts before starting another group."""
    journals, ready, submitted, other = [], [], [], []
    for run in state.hot_runs():
        if run["target_ref"] != target or "request" not in run or run["instance_id"] != instance_id:
            continue
        pending = absorption_journal(run)
        publishing = {row["slice_id"]: row for row in group_rows(run, pending)} if pending else {}
        matched = False
        for sid in run["planned_slices"]:
            item = run["slices"][sid]
            row = publishing.get(sid) or item.get("lease")
            if not row:
                continue
            outstanding = unreported(item, row)
            if wanted and row["lease_id"] not in wanted:
                continue
            if not wanted and row["state"] not in OPEN_LEASE_STATES and not outstanding:
                continue
            matched = True
            if outstanding and row["state"] in ("ABSORBED", "ESCALATED"):
                ready.append(projected(row))
            elif row["state"] == "SUBMITTED":
                submitted.append(projected(row))
            else:
                other.append(projected(row))
        if matched and pending:
            journals.append(run["run_id"])
    return journals, ready + submitted + other


def retire_reported_absorbed(state, target, instance_id, *, exclude_run_id=None):
    for prev in state.hot_runs():
        if (prev["run_id"] == exclude_run_id or prev["target_ref"] != target
                or prev["instance_id"] != instance_id or "request" not in prev):
            continue
        sids = sorted(sid for sid, item in prev["slices"].items()
                      if (row := item.get("lease")) and row["state"] == "ABSORBED" and unreported(item, row))
        if not sids:
            continue
        with state.run_lock(prev["run_id"]):
            locked = state.run(prev["run_id"])
            changed = False
            for sid in sids:
                item = locked["slices"][sid]
                if (row := item.get("lease")) and row["state"] == "ABSORBED" and unreported(item, row):
                    with state.slice_lock(prev["run_id"], sid):
                        item["reported"] = True
                        changed = True
            if changed:
                save_run(state, locked)


def worker_scopes(state, target):
    scopes = []
    for lease in open_for(state, target):
        _compile(lease.write_scope)
        scopes.append(lease.write_scope)
    return tuple(scopes)


def occupied_scopes(state, target, exclude=()) -> list[Scope]:
    # Keep the input and wildcard product budgets local to each lease.
    occupied = [_compile(row.write_scope) for row in open_for(state, target) if row.lease_id not in exclude]
    occupied.extend(_compile(scope) for scope in _records.active_scopes(state, target))
    return occupied


def require_clear(state, target, phase, *, exclude_delegation=None):
    if open_for(state, target) or _records.active_scopes(state, target, exclude_delegation):
        raise BbxError(phase, "OPEN_LEASES", target)


def require_available(state, run, scope, *, exclude=None):
    _records.require_active_branch(state, run["target_ref"], run=run, scope=scope)
    check_scope(scope, occupied_scopes(state, run["target_ref"], (exclude,)))


def require_owner(run, item, lease_id, expected="ACTIVE"):
    row = item.get("lease")
    if (not row or row["lease_id"] != lease_id or row["state"] != expected
            or row["instance_id"] != run["instance_id"] or row["generation"] != item["generation"]
            or row["run_id"] != run["run_id"] or row["slice_id"] != item["slice_id"]
            or row["branch"] != short_branch_name(run["target_ref"])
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


def unstarted_recovery(item):
    row = item.get("recovery")
    return (isinstance(row, dict) and row["state"] == "ESCALATED" and item.get("host_released") is True
            and all(row[key] is None for key in (
                "pool_instance_id", "thread_id", "turn_id", "candidate_oid", "manifest_sha256")))


def prepare_manual(run, item):
    """Retire only a settled escalation. The original request and tickets stay immutable."""
    row = item.get("lease")
    if "reservation" in item:
        if not row or row["state"] != "ESCALATED":
            raise BbxError("lease", "LEASE_REQUIRED", run["run_id"])
        require_owner(run, item, row["lease_id"], "ESCALATED")
        item["recovery"] = item.pop("lease")
        del item["reservation"], item["preflight_reserved"], item["reserved_effort"]
    elif (row and row["state"] in OPEN_LEASE_STATES) or ("request" in run and "recovery" not in item):
        raise BbxError("lease", "LEASE_REQUIRED", run["run_id"])
    # The stable dispatcher uses workspace_generation even after the lease advances.
    # Freeze the original checkout for GC only, before any pure Git HEAD change.
    generation = item.get("workspace_generation", item["generation"])
    physical = "workspace_timing" in item or not item["ready"] or "workspace_generation" in item
    if physical and generation is not None:
        item["retired_workspace"] = dict(generation=generation, base_sha=item["base_sha"], head_sha=item["head_sha"])
        item["workspace_generation"] = None


def require_manual_publication(run):
    if "request" in run and (
        (_state.pending_landing(run) or {}).get("mode") == "absorb_group"
        or not any("recovery" in item for item in run["slices"].values())
        or any(item.get("lease", {}).get("state") in OPEN_LEASE_STATES for item in run["slices"].values())
    ):
        raise BbxError("lease", "LEASE_REQUIRED", run["run_id"])


def publishable(item):
    return item["staged_oid"] and not pending_rebase(item) and not item["pending_recast"]


def check_publication(state, run):
    """Check the frozen journal participants or reacquire all staged scopes for a new CAS."""
    _records.require_active_branch(state, run["target_ref"], run=run)
    require_manual_publication(run)
    prior = (run.get("partial_landed") or {}).get("slice_heads", {})
    pending = _state.pending_landing(run)
    # Journal heads are cumulative. Only the increment owns publication leases.
    participants = pending["slice_heads"].keys() - prior.keys() if pending else None
    owned = {row["lease_id"] for row in run.get("publication_leases", ())}
    occupied = occupied_scopes(state, run["target_ref"], owned)
    reservations = {}
    for sid, item in run["slices"].items():
        if participants is not None and sid not in participants:
            continue
        if sid in prior or not publishable(item):
            continue
        if "request" in run and "recovery" not in item:
            raise BbxError("lease", "LEASE_REQUIRED", sid)
        attempt = next((r for r in item["rounds"] if r["round_id"] == item["staged_round_id"]), None)
        if not attempt or not attempt.get("lease_id") or attempt.get("generation") != item["generation"]:
            raise BbxError("lease", "LEASE_REQUIRED", sid)
        scope = attempt["spec"]["scope"]["allowed"]
        _records.require_active_branch(state, run["target_ref"], run=run, scope=scope)
        compiled = check_scope(scope, occupied)
        # Recovered tickets retain exclusive ownership. Ordinary batches support shared replay.
        if "recovery" in item:
            occupied.append(compiled)
        reservations[sid] = ScopeLease(
            attempt["lease_id"], run["run_id"], short_branch_name(run["target_ref"]),
            run["instance_id"], run["run_id"], sid, item["generation"], "SUBMITTED", tuple(scope),
            attempt_id=attempt.get("budget", {}).get("attempt_id", ""), candidate_oid=item["staged_oid"],
        )
    if participants is not None:
        frozen = run.get("publication_leases", ())
        if (not participants or reservations.keys() != participants or len(frozen) != len(participants)
                or reservations != {row["slice_id"]: projected(row) for row in frozen}):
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
        for run in state.hot_runs():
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
                    save_run(state, run)


def result_unknown(turn):
    # A lost client connection after acknowledgement has no terminal pool reply.
    return (turn["stop_unconfirmed"] or turn["start_unknown"] or turn["pool_exited"]
            or (turn["reason"] == "pool_unavailable"
                and bool(turn["metrics"].get("started_attempt_ids"))))


def finish(item, attempt):
    row = item["lease"]
    turn = attempt["turn"]
    # Opening or resuming a thread alone does not prove a turn started.
    started = bool(turn["turn_id"] or turn.get("started_attempt_ids"))
    bind(row, turn["pool_instance_id"], turn["session_id"] if started else None, turn["turn_id"])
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


def save_delegation(state, lease):
    _state.write_json(_records.delegation_path(state, lease.delegation_id, create=True), asdict(lease))


def finish_merge(state, record):
    """Complete the same transition on a CAS retry or a recovered journal."""
    key = record["delegation_id"]
    lease = _records.read_delegation(state, key)
    if (lease.generation != record["delegation_generation"]
            or lease.child_instance_id != record["instance_id"]
            or lease.parent_instance_id != record["parent_instance_id"]):
        raise BbxError("delegate", "DELEGATION_MISMATCH", key)
    oid = record["main_after"]
    if record.get("takeover"):
        if (lease.state != "ESCALATED" or lease.frozen_draft_sha != record["verified_sha"]
                or lease.takeover_oid not in (None, oid)):
            raise BbxError("delegate", "DRAFT_MISMATCH", key)
        updated = replace(lease, takeover_oid=oid)
    else:
        if lease.state not in ("ACTIVE", "ABSORBED") or lease.merged_oid not in (None, oid):
            raise BbxError("delegate", "DELEGATION_REVOKED", key)
        updated = replace(lease, state="ABSORBED", merged_oid=oid)
    if updated != lease:
        save_delegation(state, replace(updated, updated_ts=time()))
