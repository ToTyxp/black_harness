"""Lease invariants shared by dispatch, recovery, review and publication.

The run snapshot is the WAL. A single rename publishes the entire request,
its tickets, reservations and scopes. No secondary index can release a scope.
"""

from dataclasses import asdict, dataclass, is_dataclass, replace
from hashlib import sha256
import os
from time import time
from uuid import uuid4

from contracts.primitives.json_strict import dumps_bytes_strict
from contracts.ports.runner_contract import runner_authority_for
from contracts.ports.worktree_contract import OPEN_LEASE_STATES, ReadPin, ScopeLease
from contracts.primitives.path_rules import Scope, compile_scope, write_scopes_overlap
from vocab import LEASES_SUBDIR, BbxError, parse_run_id, parse_slice_id, short_branch_name

from . import _records, _state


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


@dataclass(frozen=True)
class ContextLocator:
    repo: str
    run_id: str
    slice_id: str
    lease_id: str
    generation: int


def _context_root(config, *, create=False):
    return _state.directory(config / "context-leases", create=create)


def _context_name(key):
    if not key or "/" in key:
        raise BbxError("lease", "LEASE_MISMATCH", key)
    return key + ".json"


def context_locators(config):
    for path in sorted(_state.scan(_context_root(config), "*.json")):
        locator = ContextLocator(**_state.read_json(path))
        if (path.name != _context_name(locator.lease_id) or type(locator.generation) is not int
                or not os.path.isabs(locator.repo)):
            raise BbxError("rollback", "LEASE_MISMATCH", str(path))
        parse_run_id(locator.run_id)
        parse_slice_id(locator.slice_id)
        yield locator


def track_context(config, repo, row):
    """Register rollback-sensitive journals, context turns and candidates before publication."""
    config.mkdir(mode=0o700, parents=True, exist_ok=True)
    root = _context_root(config, create=True)
    _state.sync_directory(config)
    locator = ContextLocator(str(repo), row["run_id"], row["slice_id"], row["lease_id"], row["generation"])
    _state.write_json(root / _context_name(locator.lease_id), asdict(locator))


def publication_pending(run, item, attempt):
    """A synchronous HEAD can still be staged via reverify without a live lease."""
    if (run["landed"] or run.get("merged_verified_sha")
            or item["slice_id"] in (run.get("partial_landed") or {}).get("slice_heads", {})):
        return False
    if item["pending_rebase"] and attempt["generation"] == item["generation"]:
        # The stable runtime interprets this journal as a physical workspace rebuild.
        return True
    oid = attempt.get("pinned_oid")
    return bool(oid and attempt.get("dynamic_read_pins") and (
        oid in (item["pending_stage"], item["staged_oid"], item["head_sha"])
        or attempt["state"] == "started"))


def _retired_instance(state, run):
    snapshot = _records.read_instance(state, _records.instance_path(state, run["target_ref"]))
    return snapshot is not None and (
        snapshot.record["instance_id"] != run["instance_id"] or snapshot.record.get("merged_verified_sha")
        or snapshot.lease and snapshot.lease.state != "ACTIVE")


def rollback_attempt(config, state, locator):
    run = state.run(locator.run_id)
    item = run["slices"][locator.slice_id]
    key = locator.lease_id
    attempt = next((a for a in item["rounds"] if a.get("lease_id") == key), None)
    if (str(state.primary) != locator.repo or item["slice_id"] != locator.slice_id
            or not attempt or attempt["generation"] != locator.generation
            or attempt.get("runner_authority") != runner_authority_for(config)):
        raise BbxError("rollback", "LEASE_MISMATCH", key)
    row = item.get("lease")
    live = row and row["lease_id"] == key and row["state"] in OPEN_LEASE_STATES
    if publication_pending(run, item, attempt) and (live or not _retired_instance(state, run)):
        detail = f"CONTEXT_LEASE_PENDING {locator.run_id}/{locator.slice_id} {key}"
        raise BbxError("rollback", "CONTEXT_LEASE_PENDING", detail)
    if not live:
        forget_context(config, key)
        return None
    require_owner(run, item, key, row["state"])
    if attempt != item["rounds"][-1] or row["state"] == "SUBMITTED" or not attempt.get("context_rounds"):
        raise BbxError("rollback", "CONTEXT_LEASE_PENDING", f"CONTEXT_LEASE_PENDING {key}")
    return row, attempt


def retire_candidates(config, item):
    """Only after a durable landing or recast can all candidate locators be retired."""
    for attempt in item["rounds"]:
        if attempt.get("lease_id") and "dynamic_read_pins" in attempt:
            forget_context(config, attempt["lease_id"])


def forget_context(config, key):
    root = _context_root(config)
    try:
        (root / _context_name(key)).unlink()
    except FileNotFoundError:
        return
    _state.sync_directory(root)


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
    return [run for _, run in state.iter_runs_with_mtime()]


def open_for(state, target):
    return tuple(row for run in state.hot_runs() if run["target_ref"] == target for row in open_in_run(run))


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
    if "request" in run and (
        not any("recovery" in item for item in run["slices"].values())
        or any(item.get("lease", {}).get("state") in OPEN_LEASE_STATES for item in run["slices"].values())
    ):
        raise BbxError("lease", "LEASE_REQUIRED", run["run_id"])


def publishable(item):
    return item["staged_oid"] and not item["pending_rebase"] and not item["pending_recast"]


def check_publication(state, run):
    """Reacquire write scopes under policy_lock for the staged batch CAS."""
    _records.require_active_branch(state, run["target_ref"], run=run)
    require_manual_publication(run)
    prior = (run.get("partial_landed") or {}).get("slice_heads", {})
    owned = {row["lease_id"] for row in run.get("publication_leases", ())}
    occupied = occupied_scopes(state, run["target_ref"], owned)
    reservations = {}
    for sid, item in run["slices"].items():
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
