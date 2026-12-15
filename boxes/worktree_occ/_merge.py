"""Publish gated children to their parent and reviewed trunks to main."""

from contextlib import ExitStack
from dataclasses import asdict, dataclass, replace
from hashlib import sha256
import os
from pathlib import Path
from time import monotonic

from contracts.worktree_contract import BranchInstanceSnapshot, MergedChildRecord, MergeConfirmation
from vocab import BbxError, parse_commit_oid, parse_run_id

from . import _git as g, _lease_state as leases, _verify
from ._delivery import (
    _branch_runs, _clean_child_checkout, _finish_landing, _finish_merge, _included_pending_merges,
    _merge_owner, _unsealed_branch, child_ref, load_branch_snapshot, registered_child, save_branch_snapshot,
)
from ._review import _aligned_review, _parent_objective, _plan_sha256, review_status
from ._state import read_json, write_json
from .hooks.rules import fold, matches


@dataclass(frozen=True)
class _ChildGate:
    child: BranchInstanceSnapshot
    parent: BranchInstanceSnapshot
    checkout: Path
    verified: str
    current: str


def _elapsed_ms(start):
    return int((monotonic() - start) * 1000)


def merge(repo, state, branch, verified_sha, *, cleanup=False, confirm=None):
    return _merge_branch_to_base(repo, state, branch, verified_sha, cleanup=cleanup, subbranch=False, confirm=confirm)


def merge_branch(repo, state, branch, verified_sha, *, cleanup=False):
    return _merge_branch_to_base(repo, state, branch, verified_sha, cleanup=cleanup, subbranch=True)


def _merge_branch_to_base(repo, state, branch, verified_sha, *, cleanup, subbranch, confirm=None):
    target = child_ref(branch)
    verified = parse_commit_oid(verified_sha, phase="merge")
    approved = gated = None
    gate_ms = 0
    while True:
        with state.policy_lock(), ExitStack() as locks:
            leases.require_clear(state, target, "merge")
            snapshot = load_branch_snapshot(state, target)
            records = state.subdir("merges", create=True)
            paths = _merge_records(records, target, snapshot.instance_id if snapshot else None,
                                   verified, g.ref_oid(repo, target))
            prior = paths[2] or paths[3] or {}
            dest = snapshot.contract.base_ref if snapshot else prior.get("dest_ref", g.MAIN_REF)
            if subbranch:
                leases.require_clear(state, dest, "merge")
            if subbranch and not dest.startswith("refs/heads/feat/"):
                raise BbxError("merge", "NOT_A_SUBBRANCH", target)
            if not subbranch and dest != g.MAIN_REF:
                raise BbxError("merge", "SUBBRANCH_USE_MERGE_BRANCH", target)
            # Finish included child journals before taking their parent as a source or destination.
            pending = list(_included_pending_merges(repo, state, {dest}, destinations={target, dest}))
            needed = {parse_run_id(owner, phase="merge") for _, _, row in pending for owner in row["run_ids"]}
            if subbranch:
                needed.update(_branch_runs(state, dest))
            runs = _branch_runs(state, target)
            for run_id in sorted(runs.keys() | needed):
                locks.enter_context(state.run_lock(run_id))
            for path, pending_path, row in pending:
                if pending_path != paths[1]:
                    _finish_merge(repo, state, path, pending_path, row)
            snapshot = load_branch_snapshot(state, target)
            if approved is not None and approved != snapshot:
                raise BbxError("merge", "MERGE_CONFIRMATION_STALE", target)
            result = _merge_into(repo, state, target, dest, verified, runs, paths=paths, cleanup=cleanup,
                                 snapshot=snapshot, confirmed=approved is not None, gated=gated, gate_ms=gate_ms)
            if not isinstance(result, (MergeConfirmation, _ChildGate)):
                return result
        # Gates and human confirmation run without policy, run or Git ref locks.
        if isinstance(result, _ChildGate):
            started = monotonic()
            checked = _verify.verify_at(result.checkout, result.child.contract.gate, verified, dest, result.current)
            if not checked["ok"]:
                raise BbxError("merge", "CHILD_GATE_FAILED", checked["output_tail"] or checked["reason"],
                               details={"gate_result": checked})
            gated, gate_ms = result, _elapsed_ms(started)
            continue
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


def _fresh_review(repo, snapshot, verified, current, parent=None):
    contract = snapshot.contract
    last = snapshot.reviews[-1] if snapshot.reviews else None
    if (not contract.gate.strip() or not (contract.plan or contract.goal.strip())
            or review_status(repo, snapshot, verified, current) != "FRESH"
            or not _aligned_review(snapshot, last)
            or last.plan_sha256 != _plan_sha256(contract.plan)
            or (parent and _reviewed_parent(last) != _parent_objective(parent))):
        return None
    return last


def _require_delivery_review(repo, snapshot, verified, current):
    review = _fresh_review(repo, snapshot, verified, current)
    if review is None:
        raise BbxError("merge", "DELIVERY_REVIEW_REQUIRED", snapshot.target_ref)
    return review


def verified_delivery(repo, state, snapshot, verified_sha):
    verified = parse_commit_oid(verified_sha, phase="delivery")
    target = child_ref(snapshot.target_ref)
    with state.policy_lock():
        leases.require_clear(state, target, "delivery")
        active = _unsealed_branch(repo, state, target)
        if (active.instance_id != snapshot.instance_id or active.coordinator != snapshot.coordinator
                or active.contract_version != snapshot.contract_version or active.contract != snapshot.contract):
            raise BbxError("delivery", "BRANCH_INSTANCE_MISMATCH", target)
        if g.ref_oid(repo, target) != verified:
            raise BbxError("delivery", "CHILD_SHA_MISMATCH", target)
        base = active.contract.base_ref
        if _clean_child_checkout(repo, state, target, verified) is None:
            raise BbxError("delivery", "CHILD_WORKTREE_REQUIRED", target)
        if base != g.MAIN_REF:
            return None
        prior = len(snapshot.reviews)
        if len(active.reviews) <= prior or active.reviews[:prior] != snapshot.reviews:
            raise BbxError("delivery", "NEW_REVIEW_REQUIRED", target)
        return _require_delivery_review(repo, active, verified, g.ref_oid(repo, base))


def _protect(paths, patterns):
    for path in paths:
        if any(matches(fold(path), pattern) for pattern in patterns):
            raise BbxError("merge", "GIT_FENCE_DENY", f"Protected path: {path}")


def _child_delta(repo, current, verified, patterns):
    base = g.line(repo, "merge-base", current, verified)
    files = g.diff_paths(repo, base, verified)
    _protect(files, patterns)
    if current != base:
        parent_paths = set(map(fold, g.diff_paths(repo, base, current)))
        overlap = sorted(path for path in files if fold(path) in parent_paths)
        if overlap:
            raise BbxError("merge", "MERGE_OVERLAP_REQUIRES_SYNC", ", ".join(overlap),
                           details={"overlap_files": overlap})
    return files, current == base


def _merge_commit(repo, current, verified, target, patterns):
    merged = g.git(repo, "merge-tree", "--write-tree", "--no-messages", current, verified, check=False)
    if merged.returncode == 1:
        raise BbxError("merge", "MERGE_CONFLICT", target)
    if merged.returncode:
        raise BbxError("git", "GIT_FAILED", os.fsdecode(merged.stderr).strip() or "merge-tree",
                       exit_code=merged.returncode)
    tree = os.fsdecode(merged.stdout).strip()
    _protect(g.diff_paths(repo, current, tree), patterns)
    return g.line(repo, "-c", f"user.name={g.IDENTITY_CONFIG['user.name']}",
                  "-c", f"user.email={g.IDENTITY_CONFIG['user.email']}", "commit-tree", "--no-gpg-sign",
                  tree, "-p", current, "-p", verified, "-m", f"Merge {target}")


def _prepare_child(repo, state, request, pending, gated, gate_ms):
    child, parent = request.child, request.parent
    current, verified = request.current, request.verified
    if gated is not None and request != gated:
        raise BbxError("merge", "BRANCH_CAS_FAILED", child.target_ref)
    if pending and pending["parent_instance_id"] != parent.instance_id:
        raise BbxError("merge", "BRANCH_INSTANCE_MISMATCH", parent.target_ref)
    checkout = g.checkout_for_update(repo, parent.target_ref, required=True)
    g.needs_checkout_update(checkout, parent.target_ref, current, pending["main_after"] if pending else current,
                            recovering=bool(pending))
    if not child.contract.gate.strip():
        raise BbxError("merge", "CHILD_GATE_FAILED", "Child gate is required")
    started = monotonic()
    patterns = tuple(map(fold, parent.contract.protect + child.contract.protect))
    files, fast_forward = _child_delta(repo, current, verified, patterns)
    review = _fresh_review(repo, child, verified, current, parent)
    cached = child.gate_verified_sha == verified and child.gate_verified_contract_version == child.contract_version
    if not cached and not review and gated is None:
        return request
    if gated is not None:
        save_branch_snapshot(state, replace(child, gate_verified_sha=verified,
                                            gate_verified_contract_version=child.contract_version))
    if pending:
        after = pending["main_after"]
        if fast_forward:
            matches_source = after == verified
        else:
            matches_source = g.line(repo, "show", "-s", "--format=%P", after).split() == [current, verified]
        if not matches_source:
            raise BbxError("merge", "MERGE_RECORD_CONFLICT", verified)
        _protect(g.diff_paths(repo, current, after), patterns)
    else:
        after = verified if fast_forward else _merge_commit(repo, current, verified, child.target_ref, patterns)
    row = MergedChildRecord(
        child.target_ref, child.instance_id, verified, current, after, review is not None,
        parent_instance_id=parent.instance_id, parent_contract_version=parent.contract_version,
        parent_plan_sha256=review.parent_plan_sha256 if review else _plan_sha256(parent.contract.plan),
        changed_files=files,
        review_out_path=review.out_path if review else None, merge_parents=() if fast_forward else (current, verified),
    )
    timing = pending["timing"] if pending and "timing" in pending else {
        "child_gate_ms": gate_ms, "merge_construct_ms": _elapsed_ms(started), "cas_checkout_ms": 0,
    }
    return row, timing


def _dispositions(repo, state, runs, identity, verified):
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
    return dispositions


def _merge_into(repo, state, target, dest_ref, verified, runs, *, paths, cleanup, snapshot, confirmed, gated, gate_ms):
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
        if (subbranch and previous and (main := g.ref_oid(repo, g.MAIN_REF))
                and g.ancestor(repo, previous["main_after"], main)):
            return _finish_merge(repo, state, path, pending_path, previous, cleanup=cleanup)
        raise BbxError("merge", "BASE_BRANCH_MISSING" if subbranch else "MAIN_BRANCH_MISSING", dest_ref)
    if record and g.ancestor(repo, record["main_after"], current):
        return _finish_merge(repo, state, path, pending_path, record, cleanup=cleanup)
    if previous or (pending and pending["main_before"] != current):
        raise BbxError("merge", "BASE_MOVED" if subbranch else "MAIN_MOVED", verified)
    if g.ref_oid(repo, target) != verified:
        raise BbxError("merge", "CHILD_SHA_MISMATCH", target)
    if snapshot is None or (child_wt := _clean_child_checkout(repo, state, target, verified)) is None:
        raise BbxError("merge", "CHILD_WORKTREE_REQUIRED", target)
    identity = snapshot.instance_id
    after = verified
    if subbranch:
        parent = _registered_parent(repo, state, snapshot, dest_ref)
        request = _ChildGate(snapshot, parent, child_wt, verified, current)
        prepared = _prepare_child(repo, state, request, pending, gated, gate_ms)
        if isinstance(prepared, _ChildGate):
            return prepared
        row, timing = prepared
        after = row.parent_after
    else:
        if not g.ancestor(repo, current, verified):
            raise BbxError("merge", "NON_FAST_FORWARD", verified)
        accepted = _require_delivery_review(repo, snapshot, verified, current)
        if snapshot.coordinator == "codex" and not confirmed:
            checkout = g.checkout_for_update(repo, dest_ref, required=True)
            g.needs_checkout_update(checkout, dest_ref, current, verified, recovering=bool(pending))
            return MergeConfirmation(repo, target.removeprefix("refs/heads/"), identity, snapshot.contract_version,
                                     current, verified, accepted.diff_stat, cleanup)

    dispositions = _dispositions(repo, state, runs, identity, verified)
    record = {"target_ref": target, "instance_id": identity, "main_before": current,
              "main_after": after, "verified_sha": verified, "run_ids": sorted(dispositions),
              "slice_dispositions": dispositions, "dest_ref": dest_ref}
    if subbranch:
        evidence = asdict(row)
        for field in ("changed_files", "merge_parents"):
            evidence[field] = list(evidence[field])
        record.update(parent_instance_id=parent.instance_id, merged_child=evidence, timing=timing)
    started = monotonic()
    g.advance(repo, dest_ref, current, after, verify=((target, verified),),
              recovering=bool(pending), require_checkout=True,
              record=lambda: write_json(pending_path, {**record, "cleanup": cleanup}))
    if subbranch:
        timing["cas_checkout_ms"] = _elapsed_ms(started)
    return _finish_merge(repo, state, path, pending_path, record, cleanup=cleanup)
