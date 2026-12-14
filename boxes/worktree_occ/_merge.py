"""Require current review evidence before publishing a delivery to its parent."""

from contextlib import ExitStack
from dataclasses import asdict
from hashlib import sha256
import os

from contracts.worktree_contract import MergedChildRecord, MergeConfirmation
from vocab import BbxError, parse_commit_oid, parse_run_id

from . import _git as g
from ._delivery import (
    _branch_runs, _clean_child_checkout, _finish_landing, _finish_merge, _included_pending_merges,
    _merge_owner, _unsealed_branch, child_ref, load_branch_snapshot, registered_child,
)
from ._review import _aligned_review, _parent_objective, _plan_sha256, review_status
from ._state import read_json, write_json


def merge(repo, state, branch, verified_sha, *, cleanup=False, confirm=None):
    return _merge_branch_to_base(repo, state, branch, verified_sha, cleanup=cleanup, subbranch=False, confirm=confirm)


def merge_branch(repo, state, branch, verified_sha, *, cleanup=False):
    return _merge_branch_to_base(repo, state, branch, verified_sha, cleanup=cleanup, subbranch=True)


def _merge_branch_to_base(repo, state, branch, verified_sha, *, cleanup, subbranch, confirm=None):
    target = child_ref(branch)
    verified = parse_commit_oid(verified_sha, phase="merge")
    recovery_runs = set()
    approved = None
    while True:
        with ExitStack() as locks:
            run_ids = set(_branch_runs(state, target)) | recovery_runs
            for run_id in sorted(run_ids):
                locks.enter_context(state.run_lock(run_id))
            with state.policy_lock():
                runs = _branch_runs(state, target)
                # Run creation can add a run while merge acquires its locks.
                if not runs.keys() <= run_ids:
                    continue
                snapshot = load_branch_snapshot(state, target)
                records = state.subdir("merges", create=True)
                paths = _merge_records(records, target, snapshot.instance_id if snapshot else None,
                                       verified, g.ref_oid(repo, target))
                prior = paths[2] or paths[3] or {}
                dest = snapshot.contract.base_ref if snapshot else prior.get("dest_ref", g.MAIN_REF)
                if subbranch and not dest.startswith("refs/heads/feat/"):
                    raise BbxError("merge", "NOT_A_SUBBRANCH", target)
                if not subbranch and dest != g.MAIN_REF:
                    raise BbxError("merge", "SUBBRANCH_USE_MERGE_BRANCH", target)
                # Finish included child journals before taking their parent as a source or destination.
                pending = list(_included_pending_merges(repo, state, {dest}, destinations={target, dest}))
                needed = {parse_run_id(owner, phase="merge") for _, _, row in pending for owner in row["run_ids"]}
                if not needed <= run_ids:
                    recovery_runs.update(needed)
                    continue
                for path, pending_path, row in pending:
                    if pending_path != paths[1]:
                        _finish_merge(repo, state, path, pending_path, row)
                snapshot = load_branch_snapshot(state, target)
                if approved is not None and approved != snapshot:
                    raise BbxError("merge", "MERGE_CONFIRMATION_STALE", target)
                result = _merge_into(repo, state, target, dest, verified, runs, paths=paths, cleanup=cleanup,
                                     snapshot=snapshot, confirmed=approved is not None)
                if not isinstance(result, MergeConfirmation):
                    return result
        # No run, policy, or Git ref locks are held while waiting for a person.
        if confirm is None or confirm(result) is not True:
            raise BbxError("merge", "MERGE_CONFIRMATION_REQUIRED", target)
        approved = snapshot


def _merge_records(records, target, identity, verified, tip):
    def read_pair(key):
        path, pending_path = records / f"{key}.json", records / f".{key}.pending"
        return path, pending_path, read_json(path), read_json(pending_path)

    expected = (target, identity, verified)
    legacy = read_pair(verified)
    if identity is None and tip is None:
        # A cleanup retry has only the target and SHA to locate its most recent receipt.
        history = [
            (candidate.stat().st_mtime_ns, candidate, record)
            for candidate in records.glob(f"{verified}*.json")
            if (record := read_json(candidate)) and record["target_ref"] == target
            and record["verified_sha"] == verified
        ]
        if history:
            _, path, previous = max(history)
            expected = _merge_owner(previous)
            legacy = read_pair(path.stem)
        elif legacy[3] is not None and legacy[3]["target_ref"] == target:
            expected = _merge_owner(legacy[3])
    selected = legacy
    owners = {_merge_owner(row) for row in legacy[2:] if row is not None}
    if identity is not None or (tip is not None and owners - {expected}):
        if identity is None and any(owner[0] != target for owner in owners):
            raise BbxError("merge", "MERGE_RECORD_CONFLICT", verified)
        instance_key = sha256(os.fsencode(f"{target}\0{identity or ''}")).hexdigest()[:24]
        qualified = read_pair(f"{verified}.{instance_key}")
        if any(row is not None for row in qualified[2:]) or owners - {expected}:
            selected = qualified
    for row in selected[2:]:
        if row is None:
            continue
        owner = _merge_owner(row)
        if owner[0] != target or owner[2] != verified:
            raise BbxError("merge", "MERGE_RECORD_CONFLICT", verified)
        if owner != expected:
            raise BbxError("merge", "BRANCH_INSTANCE_MISMATCH", target)
    return selected


def _registered_parent(repo, state, snapshot, dest_ref):
    parent = load_branch_snapshot(state, dest_ref)
    if parent is None or registered_child(repo, state, dest_ref) is None:
        raise BbxError("merge", "CHILD_WORKTREE_REQUIRED", dest_ref)
    if parent.merged_verified_sha:
        raise BbxError("merge", "BASE_BRANCH_SEALED", dest_ref)
    if not snapshot or snapshot.coordinator != parent.coordinator:
        raise BbxError("merge", "COORDINATOR_MISMATCH", dest_ref)
    return parent


def _reviewed_parent(last):
    if last is None:
        return None, None, None
    return last.parent_instance_id, last.parent_contract_version, last.parent_plan_sha256


def _require_delivery_review(repo, state, snapshot, verified, current, parent):
    contract = snapshot.contract
    if _clean_child_checkout(repo, state, snapshot.target_ref, verified) is None:
        raise BbxError("merge", "CHILD_WORKTREE_REQUIRED", snapshot.target_ref)
    last = snapshot.reviews[-1] if snapshot.reviews else None
    if (not contract.gate.strip() or not (contract.plan or contract.goal.strip())
            or review_status(repo, snapshot, verified, current) != "FRESH"
            or not _aligned_review(snapshot, last)
            or last.plan_sha256 != _plan_sha256(contract.plan)
            or (parent and _reviewed_parent(last) != _parent_objective(parent))):
        raise BbxError("merge", "DELIVERY_REVIEW_REQUIRED", snapshot.target_ref)
    return last


def verified_delivery(repo, state, snapshot, verified_sha):
    verified = parse_commit_oid(verified_sha, phase="delivery")
    target = child_ref(snapshot.target_ref)
    with state.policy_lock():
        active = _unsealed_branch(repo, state, target)
        if (active.instance_id != snapshot.instance_id or active.coordinator != snapshot.coordinator
                or active.contract_version != snapshot.contract_version or active.contract != snapshot.contract):
            raise BbxError("delivery", "BRANCH_INSTANCE_MISMATCH", target)
        prior = len(snapshot.reviews)
        if len(active.reviews) <= prior or active.reviews[:prior] != snapshot.reviews:
            raise BbxError("delivery", "NEW_REVIEW_REQUIRED", target)
        if g.ref_oid(repo, target) != verified:
            raise BbxError("delivery", "CHILD_SHA_MISMATCH", target)
        base = active.contract.base_ref
        parent = _registered_parent(repo, state, active, base) if base != g.MAIN_REF else None
        return _require_delivery_review(repo, state, active, verified, g.ref_oid(repo, base), parent)


def _merge_into(repo, state, target, dest_ref, verified, runs, *, paths, cleanup, snapshot, confirmed):
    identity = snapshot.instance_id if snapshot else None
    tip = g.ref_oid(repo, target)
    path, pending_path, previous, pending = paths
    cleanup = cleanup or bool(pending and pending.get("cleanup"))
    record = previous or pending
    if record and record.get("dest_ref", g.MAIN_REF) != dest_ref:
        raise BbxError("merge", "MERGE_RECORD_CONFLICT", verified)
    if snapshot and snapshot.merged_verified_sha and snapshot.merged_verified_sha != verified:
        raise BbxError("merge", "BRANCH_INSTANCE_SEALED", target)
    current = g.ref_oid(repo, dest_ref)
    subbranch = dest_ref != g.MAIN_REF
    if current is None:
        if subbranch and previous and (main := g.ref_oid(repo, g.MAIN_REF)) and g.ancestor(repo, verified, main):
            return _finish_merge(repo, state, path, pending_path, previous, cleanup=cleanup)
        code = "BASE_BRANCH_MISSING" if subbranch else "MAIN_BRANCH_MISSING"
        raise BbxError("merge", code, dest_ref)
    included = g.ancestor(repo, verified, current)
    if previous and not included:
        raise BbxError("merge", "BASE_MOVED" if subbranch else "MAIN_MOVED", verified)
    if not record or not included:
        if tip != verified:
            raise BbxError("merge", "CHILD_SHA_MISMATCH", target)
        if not included and not g.ancestor(repo, current, verified):
            raise BbxError("merge", "NON_FAST_FORWARD", verified)
        recovering = bool(pending and pending["main_before"] == current)
        parent = _registered_parent(repo, state, snapshot, dest_ref) if subbranch else None
        if snapshot is None:
            raise BbxError("merge", "CHILD_WORKTREE_REQUIRED", target)
        accepted_review = _require_delivery_review(repo, state, snapshot, verified, current, parent)
        if snapshot.coordinator == "codex" and not subbranch and not confirmed:
            checkout = g.checkout_for_update(repo, dest_ref, required=True)
            g.needs_checkout_update(checkout, dest_ref, current, verified, recovering=recovering)
            return MergeConfirmation(repo, target.removeprefix("refs/heads/"), identity, snapshot.contract_version,
                                     current, verified, accepted_review.diff_stat, cleanup)
        if not record or record["main_before"] != current or subbranch:
            dispositions = {}
            for run_id, run in runs.items():
                if run["instance_id"] != identity:
                    continue
                interrupted = run["pending_landing"]
                if interrupted and g.ancestor(repo, interrupted["landed_oid"], verified):
                    _finish_landing(repo, state, run, interrupted)
                landed = run["landed"] or run.get("partial_landed")
                if landed and landed.get("landed_oid") and g.ancestor(repo, landed["landed_oid"], verified):
                    dispositions[run_id] = {
                        sid: "engine_landed" if sid in landed["slice_heads"] else "coordinator_resolved"
                        for sid in run["planned_slices"]
                    }
            record = {"target_ref": target, "instance_id": identity, "main_before": current,
                      "main_after": verified, "verified_sha": verified, "run_ids": sorted(dispositions),
                      "slice_dispositions": dispositions, "dest_ref": dest_ref}
            if subbranch:
                parent_identity, parent_version, parent_digest = _reviewed_parent(accepted_review)
                record.update(parent_instance_id=parent.instance_id, merged_child=asdict(MergedChildRecord(
                    target, identity, verified, current, current if included else verified, True,
                    parent_instance_id=parent_identity, parent_contract_version=parent_version,
                    parent_plan_sha256=parent_digest,
                )))
        journal = {**record, "cleanup": cleanup}
        if not included or current == verified:
            g.advance(repo, dest_ref, current, verified, verify=((target, verified),),
                      recovering=recovering, require_checkout=True,
                      record=lambda: write_json(pending_path, journal))
        else:
            write_json(pending_path, journal)
    return _finish_merge(repo, state, path, pending_path, record, cleanup=cleanup)
