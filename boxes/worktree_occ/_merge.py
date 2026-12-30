"""Publish gated children to their parent and reviewed trunks to main."""

from contextlib import ExitStack
from dataclasses import asdict, dataclass, field, replace
import os
from pathlib import Path
from time import monotonic

from contracts.policies.review_policy import get_review_policy
from contracts.ports.worktree_contract import BranchInstanceSnapshot, MergedChildRecord, MergeConfirmation
from contracts.primitives.path_rules import fold, is_metadata_path, matches_path_globs
from contracts.primitives.source_metrics import collect_hotspot_advisories
from vocab import MERGES_SUBDIR, HEADS_PREFIX, BbxError, parse_commit_oid, parse_run_id, short_branch_name

from . import _delegations, _git as g, _lease_state as leases, _records, _verify
from ._candidate_tree import check_changed_links
from ._snapshots import (
    _clean_child_checkout, _instance_history, _read_merge, _review_interval, child_path, load_branch_snapshot,
    merge_receipts, qualified_merge_key, read_pins, registered_child, save_branch_snapshot,
)
from ._journals import (
    _check_composite, _finish_merge, _included_pending_merges, _merge_owner,
    _unsealed_branch, discard_stale, finish_included_merges, pending_merge_ref,
)
from ._landing import _finish_landing
from ._records import child_ref
from ._review import _aligned_review, _unique_merge_base, _plan_sha256, review_status
from ._state import pending_landing, write_json
from .hooks.rules import check_path


@dataclass(frozen=True)
class _ChildGate:
    child: BranchInstanceSnapshot
    parent: BranchInstanceSnapshot
    checkout: Path
    verified: str
    current: str
    landing: str | None = field(default=None, compare=False)
    construct_ms: int = field(default=0, compare=False)


def _elapsed_ms(start):
    return int((monotonic() - start) * 1000)


def merge(repo, state, branch, verified_sha, *, cleanup=False, confirm=None):
    return _merge_branch_to_base(repo, state, branch, verified_sha, cleanup=cleanup, subbranch=False, confirm=confirm)


def merge_branch(repo, state, branch, verified_sha, *, cleanup=False):
    return _merge_branch_to_base(repo, state, branch, verified_sha, cleanup=cleanup, subbranch=True)


def takeover(repo, state, branch, draft_sha):
    return _merge_branch_to_base(repo, state, branch, draft_sha, cleanup=False, subbranch=True, takeover=True)


def _parent_scope_owner(state, delegation, previous):
    if delegation and delegation.state == "ACTIVE":
        return delegation
    if not previous or previous.get("takeover") or not previous.get("delegation_id"):
        return None
    # Cleanup removes the child binding. Only a permanent receipt can identify
    # the settled delegation whose scope was audited at publication.
    owner = delegation or _records.read_delegation(state, previous["delegation_id"])
    if (owner.generation != previous.get("delegation_generation")
            or owner.child_instance_id != previous["instance_id"]
            or owner.parent_instance_id != previous.get("parent_instance_id")
            or HEADS_PREFIX + owner.child_branch != previous["target_ref"]
            or HEADS_PREFIX + owner.parent_branch != previous.get("dest_ref")):
        raise BbxError("merge", "DELEGATION_MISMATCH", previous["target_ref"])
    if owner.state != "ABSORBED" or owner.merged_oid != previous["main_after"]:
        raise BbxError("delegate", "DELEGATION_REVOKED", owner.delegation_id)
    return owner


def _require_parent_clear(state, dest, delegation, *, hot_runs=None):
    def for_branch(branch_ref):
        return None if hot_runs is None else hot_runs.get(branch_ref, {}).values()

    if not delegation:
        leases.require_clear(state, dest, "merge", runs=for_branch(dest))
        return
    # Publication and replay both require disjoint, known sibling scopes.
    if leases.open_for(state, dest, runs=for_branch(dest)):
        raise BbxError("merge", "OPEN_LEASES", dest)
    for sibling in _records.for_parent(state, dest):
        if sibling.state != "ACTIVE" or sibling.delegation_id == delegation.delegation_id:
            continue
        if (sibling.parent_instance_id != delegation.parent_instance_id
                or sibling.parent_contract_version != delegation.parent_contract_version
                or leases.scope_conflict(delegation.write_scope, sibling.write_scope)
                or any(row.instance_id == sibling.child_instance_id and row.state == "UNKNOWN"
                       for row in leases.open_for(state, child_ref(sibling.child_branch),
                                                  runs=for_branch(child_ref(sibling.child_branch))))):
            raise BbxError("merge", "OPEN_LEASES", dest)


def _merge_branch_to_base(repo, state, branch, verified_sha, *, cleanup, subbranch, confirm=None, takeover=False):
    target = child_ref(branch)
    verified = parse_commit_oid(verified_sha, phase="merge")
    approved = confirmation = gated = None
    gate_ms = 0
    while True:
        with state.policy_lock(), ExitStack() as locks:
            snapshot = load_branch_snapshot(state, target)
            records = state.subdir(MERGES_SUBDIR, create=True)
            paths = _merge_records(records, target, snapshot.instance_id if snapshot else None,
                                   verified, g.ref_oid(repo, target))
            if pending_record := paths[3]:
                destination = pending_record.get("dest_ref", g.MAIN_REF)
                if discard_stale(repo, paths[1], pending_record, g.ref_oid(repo, destination)):
                    paths = (*paths[:3], None)
            prior = paths[2] or paths[3] or {}
            dest = snapshot.contract.base_ref if snapshot else prior.get("dest_ref", g.MAIN_REF)
            delegation = None
            if takeover:
                delegation = _records.lookup(state, target)
                if (delegation.state != "ESCALATED" or delegation.takeover_oid
                        or delegation.frozen_draft_sha != verified_sha
                        or g.ref_oid(repo, _delegations.draft_ref(delegation)) != verified):
                    raise BbxError("delegate", "DRAFT_MISMATCH", target)
            elif snapshot and snapshot.contract.delegation_id:
                delegation = _records.for_child(state, snapshot)
                if delegation.state != "ABSORBED" or not prior:
                    _records.require_active_branch(state, target)
            if prior and bool(prior.get("takeover")) != takeover:
                raise BbxError("merge", "MERGE_RECORD_CONFLICT", verified)
            if prior and delegation and (prior.get("delegation_id") != delegation.delegation_id
                                         or prior.get("delegation_generation") != delegation.generation):
                raise BbxError("merge", "DELEGATION_MISMATCH", target)
            if subbranch and not dest.startswith(HEADS_PREFIX + "feat/"):
                raise BbxError("merge", "NOT_A_SUBBRANCH", target)
            if not subbranch and dest != g.MAIN_REF:
                raise BbxError("merge", "SUBBRANCH_USE_MERGE_BRANCH", target)
            # Finish included child journals before taking their parent as a source or destination.
            pending = list(_included_pending_merges(repo, state, {dest}, destinations={target, dest}))
            needed = {parse_run_id(owner, phase="merge") for _, _, row in pending for owner in row["run_ids"]}
            all_runs, hot_runs = state.runs_by_target()
            if subbranch:
                needed.update(all_runs.get(dest, ()))
            runs = dict(all_runs.get(target, ()))
            for run_id in sorted(runs.keys() | needed):
                locks.enter_context(state.run_lock(run_id))
            if recovered := finish_included_merges(repo, state, pending, skip_pending=paths[1]):
                state.refresh_runs_by_target(all_runs, hot_runs, recovered)
                runs = dict(all_runs.get(target, ()))
            leases.require_clear(state, target, "merge", runs=hot_runs.get(target, {}).values())
            if subbranch:
                _require_parent_clear(state, dest, _parent_scope_owner(state, delegation, paths[2]), hot_runs=hot_runs)
            snapshot = load_branch_snapshot(state, target)
            if approved is not None and approved != snapshot:
                raise BbxError("merge", "MERGE_CONFIRMATION_STALE", target)
            result = _merge_into(repo, state, target, dest, verified, runs, paths=paths, cleanup=cleanup,
                                 snapshot=snapshot, confirmation=confirmation, gated=gated, gate_ms=gate_ms,
                                 delegation=delegation, takeover=takeover)
            if not isinstance(result, (MergeConfirmation, _ChildGate)):
                if takeover:
                    return {"ok": True, **asdict(_records.lookup(state, target))}
                return result
        # Gates and human confirmation run without policy, run or Git ref locks.
        if isinstance(result, _ChildGate):
            started = monotonic()
            checked = _verify.verify_at(result.checkout, result.child.contract.gate,
                                        result.landing, dest, result.current,
                                        gate_policy=get_review_policy().preflight.gate_execution,
                                        config_dir=state.config_dir)
            if not checked.ok:
                raise BbxError("merge", "CHILD_GATE_FAILED", checked.output_tail or checked.reason,
                               details={"gate_result": asdict(checked)})
            gated, gate_ms = result, _elapsed_ms(started)
            continue
        if confirm is None or confirm(result) is not True:
            raise BbxError("merge", "MERGE_CONFIRMATION_REQUIRED", target)
        approved, confirmation = snapshot, result


def _merge_records(records, target, identity, verified, tip):
    def read_pair(key):
        path, pending_path = records / f"{key}.json", records / f".{key}.pending"
        return path, pending_path, _read_merge(path), _read_merge(pending_path)

    expected = (target, identity, verified)
    legacy = read_pair(verified)
    if identity is None and tip is None:
        # A cleanup retry has only the target and SHA to locate its most recent receipt.
        history = [
            (candidate.stat().st_mtime_ns, candidate, record)
            for candidate, record in merge_receipts(records, target, verified=verified)
        ]
        if history:
            _, path, previous = max(history)
            expected = (target, previous.instance_id, verified)
            legacy = read_pair(path.stem)
        elif legacy[3] is not None and legacy[3]["target_ref"] == target:
            expected = _merge_owner(legacy[3])
    selected = legacy
    owners = {_merge_owner(row) for row in legacy[2:] if row is not None}
    if identity is not None or (tip is not None and owners - {expected}):
        if identity is None and any(owner[0] != target for owner in owners):
            raise BbxError("merge", "MERGE_RECORD_CONFLICT", verified)
        qualified = read_pair(qualified_merge_key(*expected))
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


def _require_delivery_review(repo, snapshot, verified, current):
    contract = snapshot.contract
    last = snapshot.reviews[-1] if snapshot.reviews else None
    if (not contract.gate.strip() or not (contract.plan or contract.goal.strip())
            or review_status(repo, snapshot, verified, current) != "FRESH"
            or not _aligned_review(snapshot, last)
            or last.plan_sha256 != _plan_sha256(contract.plan)):
        raise BbxError("merge", "DELIVERY_REVIEW_REQUIRED", snapshot.target_ref)
    return last


def verified_delivery(repo, state, snapshot, verified_sha):
    verified = parse_commit_oid(verified_sha, phase="delivery")
    target = child_ref(snapshot.target_ref)
    with state.policy_lock():
        leases.require_clear(state, target, "delivery")
        _records.require_active_branch(state, target)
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
    try:
        for path in paths:
            if is_metadata_path(path) or matches_path_globs(path, patterns):
                raise ValueError(f"Protected path: {path}")
    except ValueError as exc:
        raise BbxError("merge", "GIT_FENCE_DENY", str(exc)) from exc


def _child_delta(repo, request, patterns, delegation):
    current, verified, parent = request.current, request.verified, request.parent
    base = _unique_merge_base(repo, current, verified)
    if delegation:
        if (delegation.parent_instance_id != parent.instance_id
                or delegation.parent_contract_version != parent.contract_version
                or base != delegation.base_sha):
            raise BbxError("merge", "DELEGATION_MISMATCH", request.child.target_ref)
        read_pins(repo, current, delegation.read_pins)
    elif not base:
        raise BbxError("merge", "MERGE_OVERLAP_REQUIRES_SYNC", request.child.target_ref)
    files = g.diff_paths(repo, base, verified)
    if delegation:
        paths = _delegations.touched(repo, base, verified, files)
        _audit_paths(paths, patterns, delegation)
    else:
        paths = files
        _protect(files, patterns)
    if current != base:
        parent_paths = set(map(fold, g.diff_paths(repo, base, current)))
        overlap = sorted(path for path in paths if fold(path) in parent_paths)
        if overlap:
            raise BbxError("merge", "MERGE_OVERLAP_REQUIRES_SYNC", ", ".join(overlap),
                           details={"overlap_files": overlap})
    return files, current == base


def _merge_commit(repo, current, verified, target, patterns):
    merged = g.merge_tree(repo, current, verified)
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


def _audit_paths(paths, patterns, lease):
    scope = {"allowed": lease.write_scope, "protected": patterns}
    try:
        for path in paths:
            check_path(path, scope)
    except ValueError as exc:
        raise BbxError("merge", "GIT_FENCE_DENY", str(exc)) from exc


def _prepare_child(repo, state, request, pending, gated, gate_ms, delegation, takeover):
    child, parent = request.child, request.parent
    current, verified = request.current, request.verified
    pre_gate_ms = 0
    if gated is not None:
        if request != gated:
            raise BbxError("merge", "BRANCH_CAS_FAILED", child.target_ref)
        pre_gate_ms = gated.construct_ms
    if pending and pending["parent_instance_id"] != parent.instance_id:
        raise BbxError("merge", "BRANCH_INSTANCE_MISMATCH", parent.target_ref)
    checkout = g.checkout_for_update(repo, parent.target_ref, required=True)
    g.needs_checkout_update(checkout, parent.target_ref, current, pending["main_after"] if pending else current,
                            recovering=bool(pending))
    if not child.contract.gate.strip():
        raise BbxError("merge", "CHILD_GATE_FAILED", "Child gate is required")
    started = monotonic()
    patterns = tuple(dict.fromkeys((*parent.contract.protect, *child.contract.protect)))
    files, fast_forward = _child_delta(repo, request, patterns, delegation)
    if fast_forward:
        after = verified
        if pending and pending["main_after"] != after:
            raise BbxError("merge", "MERGE_RECORD_CONFLICT", verified)
    elif pending or gated:
        after = pending["main_after"] if pending else gated.landing
        _check_composite(repo, current, verified, after)
        _protect(g.diff_paths(repo, current, after), patterns)
    else:
        after = _merge_commit(repo, current, verified, child.target_ref, patterns)
    if gated and gated.landing != after:
        raise BbxError("merge", "BRANCH_CAS_FAILED", child.target_ref)
    scope = {"allowed": delegation.write_scope if delegation else ("**",), "protected": patterns}
    try:
        check_changed_links(repo, current, after, scope)
    except ValueError as exc:
        raise BbxError("merge", "GIT_FENCE_DENY", str(exc)) from exc
    if delegation:
        _audit_paths(g.diff_paths(repo, current, after), patterns, delegation)
    cacheable = fast_forward and not delegation
    cached = (cacheable and child.gate_verified_sha == verified
              and child.gate_verified_contract_version == child.contract_version)
    if not takeover and not cached and gated is None:
        return replace(request, landing=after, construct_ms=_elapsed_ms(started))
    if gated and cacheable:
        save_branch_snapshot(state, replace(child, gate_verified_sha=verified,
                                            gate_verified_contract_version=child.contract_version))
    row = MergedChildRecord(
        child.target_ref, child.instance_id, verified, current, after,
        changed_files=files, merge_parents=() if fast_forward else (current, verified),
    )
    timing = pending["timing"] if pending and "timing" in pending else {
        "child_gate_ms": gate_ms, "merge_construct_ms": pre_gate_ms + _elapsed_ms(started), "cas_checkout_ms": 0,
    }
    return row, timing


def _dispositions(repo, state, runs, identity, verified):
    dispositions = {}
    for run_id, run in runs.items():
        if run["instance_id"] != identity:
            continue
        interrupted = pending_landing(run)
        if interrupted and g.ancestor(repo, interrupted["landed_oid"], verified):
            _finish_landing(repo, state, run, interrupted)
        landed = run["landed"] or run.get("partial_landed")
        if landed and landed.get("landed_oid") and g.ancestor(repo, landed["landed_oid"], verified):
            dispositions[run_id] = {
                sid: "engine_landed" if sid in landed["slice_heads"] else "coordinator_resolved"
                for sid in run["planned_slices"]
            }
    return dispositions


def _merge_into(repo, state, target, dest_ref, verified, runs, *, paths, cleanup, snapshot, confirmation, gated, gate_ms,
                delegation, takeover):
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
    source = _delegations.draft_ref(delegation) if takeover else target
    if g.ref_oid(repo, source) != verified:
        raise BbxError("merge", "CHILD_SHA_MISMATCH", target)
    if snapshot is None:
        raise BbxError("merge", "CHILD_WORKTREE_REQUIRED", target)
    child_wt = repo if takeover else _clean_child_checkout(
        repo, state, target, verified,
    )
    if child_wt is None:
        raise BbxError("merge", "CHILD_WORKTREE_REQUIRED", target)
    identity = snapshot.instance_id
    after = verified
    advisories = ()
    if subbranch:
        parent = _registered_parent(repo, state, snapshot, dest_ref)
        request = _ChildGate(snapshot, parent, child_wt, verified, current)
        prepared = _prepare_child(repo, state, request, pending, gated, gate_ms, delegation, takeover)
        if isinstance(prepared, _ChildGate):
            return prepared
        row, timing = prepared
        after = row.parent_after
    else:
        if not g.ancestor(repo, current, verified):
            raise BbxError("merge", "NON_FAST_FORWARD", verified)
        accepted = _require_delivery_review(repo, snapshot, verified, current)
        if confirmation is None:
            policy = get_review_policy().preflight.hotspot_advisory
            changed = g.diff_paths(repo, current, verified)
            advisories = collect_hotspot_advisories(
                child_wt, changed, base_sources=g.base_sources(repo, current, changed), max_file_lines=policy.max_file_lines,
                max_function_cc=policy.max_function_cc, max_items=policy.max_items,
            )
        else:
            advisories = confirmation.hotspot_advisories
        if snapshot.coordinator == "codex" and confirmation is None:
            checkout = g.checkout_for_update(repo, dest_ref, required=True)
            g.needs_checkout_update(checkout, dest_ref, current, verified, recovering=bool(pending))
            return MergeConfirmation(repo, short_branch_name(target), identity, snapshot.contract_version,
                                     current, verified, accepted.diff_stat, cleanup, hotspot_advisories=advisories)

    dispositions = _dispositions(repo, state, runs, identity, verified)
    record = {"target_ref": target, "instance_id": identity, "main_before": current,
              "main_after": after, "verified_sha": verified, "run_ids": sorted(dispositions),
              "slice_dispositions": dispositions, "dest_ref": dest_ref}
    times = _instance_history(state, snapshot)
    history = {
        "target_ref": target, "instance_id": identity, "verified_sha": verified,
        "child_wt": str(child_path(state, target)), "created_at": times.get("created_at"),
        "base_ref": snapshot.contract.base_ref, "delegation_id": snapshot.contract.delegation_id,
        "merged_at": _records.utc_now(),
    }
    if subbranch:
        evidence = asdict(row)
        for field in ("changed_files", "merge_parents"):
            evidence[field] = list(evidence[field])
        record.update(parent_instance_id=parent.instance_id, merged_child=evidence, timing=timing)
    else:
        review_times = times.get("review_times", {})
        history["reviews"] = []
        for review in snapshot.reviews:
            row = asdict(review)
            if review.out_path in review_times:
                row.update(_review_interval(review_times[review.out_path]))
            history["reviews"].append(row)
    if delegation:
        record.update(delegation_id=delegation.delegation_id, delegation_generation=delegation.generation,
                      takeover=takeover)

    def prepare_merge():
        # Rollback readers unpack both journal and receipt directly into MergeReceipt.
        # History is visible only with a published receipt for the same owner.
        if after != verified:
            g.publish_ref(repo, pending_merge_ref(path), after)
        write_json(path.with_suffix(".history"), history)
        write_json(pending_path, {**record, "cleanup": cleanup})

    started = monotonic()
    g.advance(repo, dest_ref, current, after, verify=((source, verified),),
              recovering=bool(pending), require_checkout=True,
              record=prepare_merge)
    if subbranch:
        timing["cas_checkout_ms"] = _elapsed_ms(started)
    receipt = _finish_merge(repo, state, path, pending_path, record, cleanup=cleanup)
    return replace(receipt, hotspot_advisories=advisories) if advisories else receipt
