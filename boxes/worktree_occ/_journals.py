"""Branch policy, merge journals and registration recovery."""

from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import replace
from uuid import uuid4

from contracts.ports.worktree_contract import (
    BRANCH_COORDINATORS, DEFAULT_COORDINATOR, BranchInstanceSnapshot,
)
from contracts.primitives.path_rules import scope_patterns
from vocab import (
    BbxError, DELEGATION_BRANCHES_SUBDIR, DELEGATION_BRANCH_SEP, MERGES_SUBDIR,
    is_ordinary_branch, parse_run_id,
)

from . import _git as g, _lease_state as leases, _records
from ._records import child_ref, instance_path as _instance_path, normalize_base_ref
from ._spec import validate_contract
from ._state import read_json, scan, sync_directory, write_json
from ._snapshots import (
    _cleanup_child, _delete_branch_snapshot, _read_merge, branch_snapshots, child, load_branch_snapshot,
    merge_receipt, registered_child, save_branch_snapshot,
)


def _unsealed_branch(repo, state, target, *, check_pending=True):
    snapshot = load_branch_snapshot(state, target)
    if snapshot is None:
        raise BbxError("child", "CHILD_WORKTREE_REQUIRED", target)
    if snapshot.merged_verified_sha or (check_pending and any(
            row["instance_id"] == snapshot.instance_id for _, _, row in _included_pending_merges(repo, state, {target})
    )):
        raise BbxError("child", "BRANCH_INSTANCE_SEALED", target)
    return snapshot


def check_active_branch(repo, state, target):
    """Validate without reacquiring policy_lock once pending merges are accounted for."""
    snapshot = _unsealed_branch(repo, state, target, check_pending=False)
    _records.require_active_branch(state, target)
    if not g.ref_oid(repo, target) or registered_child(repo, state, target) is None:
        raise BbxError("child", "CHILD_WORKTREE_REQUIRED", target)
    return snapshot


def active_branch(repo, state, target):
    pending = any(scan(state.subdir(MERGES_SUBDIR), ".*.pending"))
    with branch_policy(repo, state, target) if pending else nullcontext():
        return check_active_branch(repo, state, target)


def _resolve_coordinator(state, previous, base, requested, reset):
    parent = load_branch_snapshot(state, base) if base != g.MAIN_REF else None
    if requested is None:
        if parent and (not previous or reset):
            requested = parent.coordinator
        else:
            requested = previous.coordinator if previous else DEFAULT_COORDINATOR
    if requested not in BRANCH_COORDINATORS:
        raise BbxError("child", "BAD_COORDINATOR", str(requested))
    if previous and not reset and requested != previous.coordinator:
        raise BbxError("child", "COORDINATOR_IMMUTABLE", previous.target_ref)
    if parent and parent.coordinator != requested:
        raise BbxError("child", "COORDINATOR_MISMATCH", base)
    if requested == "codex" and base != g.MAIN_REF and not parent:
        raise BbxError("child", "CHILD_WORKTREE_REQUIRED", base)
    return requested


def branch_configure(repo, state, target, contract, *, reset, base_specified, coordinator):
    try:
        validate_contract(contract)
        contract = replace(contract, protect=tuple(dict.fromkeys(scope_patterns(contract.protect))))
    except (AttributeError, TypeError, ValueError) as exc:
        raise BbxError("child", "BAD_BRANCH_CONTRACT", str(exc)) from exc
    if not is_ordinary_branch(target) or contract.delegation_id or contract.delegation_depth or contract.allowed_scope:
        raise BbxError("child", "DELEGATION_MANAGED", target)
    with branch_policy(repo, state, target):
        previous = load_branch_snapshot(state, target) if g.ref_oid(repo, target) is not None else None
        if reset:
            leases.require_clear(state, target, "child")
        if base_specified is None:
            base_specified = contract.base_ref != g.MAIN_REF
        base = (previous.contract.base_ref if previous and not base_specified
                else normalize_base_ref(contract.base_ref))
        if previous and not reset and base != previous.contract.base_ref:
            raise BbxError("child", "BASE_BRANCH_IMMUTABLE", target)
        _check_base_chain(repo, state, target, base)
        coordinator = _resolve_coordinator(state, previous, base, coordinator, reset)
        contract = replace(contract, base_ref=base)
        if _records.active_scopes(state, target) and (not previous or contract != previous.contract):
            raise BbxError("child", "OPEN_LEASES", target)
        _, _, _, snapshot = child(repo, state, target, initial_contract=contract, coordinator=coordinator)
        if reset:
            replacement = BranchInstanceSnapshot(target, f"inst_{uuid4().hex}", contract=contract,
                                                 coordinator=coordinator)
            save_branch_snapshot(state, replacement, replaces=snapshot.instance_id)
            return replacement
        elif contract == snapshot.contract:
            return snapshot
        else:
            snapshot = replace(snapshot, contract=contract, contract_version=snapshot.contract_version + 1,
                               gate_verified_sha=None, gate_verified_contract_version=None)
        save_branch_snapshot(state, snapshot)
        return snapshot


def _check_base_chain(repo, state, target, base):
    seen = {target.casefold()}
    while True:
        if not is_ordinary_branch(base):
            raise BbxError("child", "DELEGATION_DEPTH_EXCEEDED", base)
        if base.casefold() in seen:
            raise BbxError("child", "BASE_BRANCH_CYCLE", base)
        if g.ref_oid(repo, base) is None:
            code = "MAIN_BRANCH_MISSING" if base == g.MAIN_REF else "BASE_BRANCH_MISSING"
            raise BbxError("child", code, base)
        if base == g.MAIN_REF:
            return
        seen.add(base.casefold())
        parent = load_branch_snapshot(state, base)
        if parent is None:
            return
        if parent.merged_verified_sha or any(row["instance_id"] == parent.instance_id
                                            for _, _, row in _included_pending_merges(repo, state, {base})):
            raise BbxError("child", "BASE_BRANCH_SEALED", base)
        base = parent.contract.base_ref


def _branch_runs(state, target):
    return {run["run_id"]: run for run in leases.runs(state) if run["target_ref"] == target}


@contextmanager
def branch_policy(repo, state, target, *, run_id=None):
    """Recover included merges before allowing changes to the branch snapshot."""
    with state.policy_lock(), ExitStack() as locks:
        pending = list(_included_pending_merges(repo, state, {target}, destinations={target}))
        run_ids = {parse_run_id(owner, phase="merge") for _, _, record in pending for owner in record["run_ids"]}
        if run_id is not None:
            run_ids.add(run_id)
        for locked_id in sorted(run_ids):
            locks.enter_context(state.run_lock(locked_id))
        for path, pending_path, record in pending:
            _finish_merge(repo, state, path, pending_path, record)
        yield


def _merge_owner(record):
    return record["target_ref"], record["instance_id"], record["verified_sha"]


def _check_composite(repo, current, verified, after):
    if not after or g.line(repo, "show", "-s", "--format=%P", after).split() != [current, verified]:
        raise BbxError("merge", "MERGE_RECORD_CONFLICT", verified)
    merged = g.merge_tree(repo, current, verified)
    if merged.returncode or merged.stdout != g.output(repo, "rev-parse", f"{after}^{{tree}}"):
        raise BbxError("merge", "MERGE_RECORD_CONFLICT", verified)


def pending_merge_ref(path):
    return f"{g.REF_ROOT}/pending-merges/{path.stem}"


def _close_journal(repo, path, pending_path, record):
    ref = pending_merge_ref(path)
    after = record["main_after"]
    if after != record["verified_sha"] and g.ref_oid(repo, ref) == after:
        g.git(repo, "update-ref", "--no-deref", "-d", ref, after)
    if pending_path.exists():
        pending_path.unlink()
        sync_directory(path.parent)


def receipt_path(pending_path):
    return pending_path.with_name(pending_path.name[1:-len(".pending")] + ".json")


def discard_pending(repo, pending_path, record):
    path = receipt_path(pending_path)
    if _read_merge(path) is None:
        path.with_suffix(".history").unlink(missing_ok=True)
    _close_journal(repo, path, pending_path, record)


def _reconcile_parent(state, receipt):
    if child_merge := receipt.merged_child:
        parent = load_branch_snapshot(state, receipt.dest_ref)
        if parent is not None and parent.instance_id == receipt.parent_instance_id:
            if child_merge.parent_after != receipt.main_after or child_merge.verified_sha != receipt.verified_sha:
                raise BbxError("merge", "MERGE_RECORD_CONFLICT", receipt.verified_sha)
            if not any(row.instance_id == child_merge.instance_id and row.parent_after == child_merge.parent_after
                       for row in parent.merged_children):
                save_branch_snapshot(state, replace(parent, merged_children=(*parent.merged_children, child_merge)))


def _seal_runs(state, record):
    target, verified = record["target_ref"], record["verified_sha"]
    for run_id in record["run_ids"]:
        run = state.run(run_id, required=False)
        if (run is not None and run["target_ref"] == target and run["instance_id"] == record["instance_id"]
                and not run.get("merged_verified_sha")):
            run["merged_verified_sha"] = verified
            leases.save_run(state, run)


def _settle_delegation(state, record):
    if record.get("delegation_id"):
        leases.finish_merge(state, record)


def _seal_child(repo, state, path, pending_path, record, receipt, cleanup):
    target, verified = record["target_ref"], record["verified_sha"]
    snapshot = load_branch_snapshot(state, target)
    identity = snapshot.instance_id if snapshot else None
    if identity == record["instance_id"]:
        tip = g.ref_oid(repo, target)
        if (cleanup or record.get("cleanup")) and tip == verified:
            if cleanup and not (read_json(pending_path) or {}).get("cleanup"):
                write_json(pending_path, {**receipt, "cleanup": True})
            _cleanup_child(repo, state, target, verified)
            snapshot = None
        elif (cleanup or record.get("cleanup")) and tip is None and registered_child(repo, state, target) is None:
            _delete_branch_snapshot(state, target)
            snapshot = None
        if snapshot and snapshot.merged_verified_sha != verified:
            history = read_json(path.with_suffix(".history"))
            ended_at = history["merged_at"] if history and _merge_owner(history) == _merge_owner(record) else None
            save_branch_snapshot(state, replace(snapshot, merged_verified_sha=verified), ended_at=ended_at)


def _finish_merge(repo, state, path, pending_path, record, *, cleanup=False):
    receipt = {key: value for key, value in record.items() if key != "cleanup"}
    verified = record["verified_sha"]
    previous = _read_merge(path)
    if previous is not None and _merge_owner(previous) != _merge_owner(record):
        raise BbxError("merge", "MERGE_RECORD_CONFLICT", verified)
    if previous is None and record["main_after"] != verified:
        _check_composite(repo, record["main_before"], verified, record["main_after"])
    result = merge_receipt(path, receipt)
    _reconcile_parent(state, result)
    _seal_runs(state, record)
    if previous is None:
        write_json(path, receipt)
    _settle_delegation(state, record)
    _seal_child(repo, state, path, pending_path, record, receipt, cleanup)
    _close_journal(repo, path, pending_path, record)
    return result


def finish_included_merges(repo, state, pending, *, skip_pending=None):
    recovered = set()
    for path, pending_path, row in pending:
        if pending_path != skip_pending:
            _finish_merge(repo, state, path, pending_path, row)
            recovered.update(parse_run_id(owner, phase="merge") for owner in row["run_ids"])
    return recovered


def discard_stale(repo, pending_path, record, tip):
    """Only discard a losing CAS after proving the destination advanced past its base."""
    before = record["main_before"]
    if not tip or tip == before or not g.ancestor(repo, before, tip):
        return False
    result = g.git(repo, "merge-base", "--is-ancestor", record["main_after"], tip, check=False)
    if result.returncode == 0:
        return False
    if result.returncode != 1:
        raise BbxError("merge", "MERGE_RECORD_CONFLICT", record["verified_sha"])
    discard_pending(repo, pending_path, record)
    return True


def _included_pending_merges(repo, state, targets, *, destinations=()):
    records = state.subdir(MERGES_SUBDIR)
    tips = {}
    for pending_path in sorted(scan(records, ".*.pending")):
        record = _read_merge(pending_path)
        if not record:
            continue
        dest = record.get("dest_ref", g.MAIN_REF)
        incoming = dest != g.MAIN_REF and dest in destinations
        if record["target_ref"] not in targets and not incoming:
            continue
        if dest not in tips:
            tips[dest] = g.ref_oid(repo, dest)
        tip = tips[dest]
        if tip and g.ancestor(repo, record["main_after"], tip):
            yield receipt_path(pending_path), pending_path, record
        else:
            discard_stale(repo, pending_path, record, tip)


def recover_open(repo, state, pending):
    """Under policy_lock, roll back only an unpublished registration."""
    record = read_json(pending)
    if record is None:
        return
    lease = _records.decode(record)
    target = child_ref(lease.child_branch)
    instance = _instance_path(state, target)
    if (is_ordinary_branch(target) or pending != instance.with_suffix(".pending") or lease.state != "ACTIVE"
            or not lease.child_branch.startswith(lease.parent_branch + DELEGATION_BRANCH_SEP)):
        raise BbxError("delegate", "DELEGATION_MISMATCH", target)
    path = _records.delegation_path(state, lease.delegation_id)
    stored = read_json(path)
    # A published instance can already have been merged and cleaned up.
    if stored is not None and stored != record:
        current = _records.decode(stored)
        if (current.child_instance_id != lease.child_instance_id or current.delegation_id != lease.delegation_id
                or current.state == "ACTIVE" and not instance.exists()):
            raise BbxError("delegate", "DELEGATION_MISMATCH", target)
    elif not instance.exists():
        if tip := g.ref_oid(repo, target):
            if tip != lease.base_sha:
                raise BbxError("delegate", "BRANCH_CAS_FAILED", target)
            _cleanup_child(repo, state, target, tip)
        if stored is not None:
            path.unlink()
            sync_directory(path.parent)
    pending.unlink()
    sync_directory(pending.parent)


def collect_branch_snapshots(repo, state, inventory, *, apply, keep_delegation, pending_targets=()):
    def orphaned(target):
        return g.ref_oid(repo, target) is None and all(entry.branch != target for entry in g.worktrees(repo))

    def reserved(snapshot, *, recheck=False):
        if snapshot.contract.delegation_id:
            return keep_delegation(_records.for_child(state, snapshot), recheck=recheck)
        return bool(_records.active_scopes(state, snapshot.target_ref))

    if apply:
        for path in scan(state.subdir(DELEGATION_BRANCHES_SUBDIR), "*.pending"):
            with state.policy_lock():
                try:
                    recover_open(repo, state, path)
                except (BbxError, OSError) as exc:
                    inventory.setdefault("warnings", []).append({"path": str(path), "detail": str(exc)})
        # Validate both stores during discovery. Only the locked recheck can authorize deletion.
        _records.effective_delegations(state)

    for snapshot in branch_snapshots(state):
        target = snapshot.target_ref
        if target in pending_targets:
            continue
        reclaimable = orphaned(target) and not leases.open_for(state, target) and not reserved(snapshot)
        inventory["branches"].append({"target_ref": target, "instance_id": snapshot.instance_id,
                                      "reclaimable": reclaimable})
        if apply and reclaimable:
            with state.policy_lock():
                if (load_branch_snapshot(state, target) == snapshot and orphaned(target)
                        and not leases.open_for(state, target) and not reserved(snapshot, recheck=True)):
                    _delete_branch_snapshot(state, target)
                    inventory["removed_branches"].append(target)
