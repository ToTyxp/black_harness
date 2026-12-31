"""Read-only run, merge and branch summaries."""

from dataclasses import asdict, dataclass
from heapq import nlargest

from contracts.ports.worktree_contract import (
    DelegationState, STATUS_GOAL_PREVIEW_CHARS, STATUS_RUNS_LIMIT, STATUS_SLICE_PREVIEW_LIMIT,
)
from contracts.primitives.text_budget import clip_utf8
from vocab import MERGES_SUBDIR, short_branch_name

from . import _snapshots, _git as g, _journals, _lease_state, _records, _review
from ._state import read_json, read_json_with_mtime, scan


def wait_receipt(run, lease):
    """Project both verification stages from the same settlement as the lease."""
    item = run["slices"][lease.slice_id]
    summary = {"ok": lease.state == "ABSORBED", **asdict(lease)}
    if lease.state == "ESCALATED":
        summary["reason"] = lease.detail
    landing = None
    if lease.state == "ABSORBED":
        landing = run["landed"] or run["partial_landed"]
        summary["landed_oid"] = landing["slice_heads"][lease.slice_id]
    if item["rounds"]:
        attempt = item["rounds"][-1]
        if attempt.get("lease_id") == lease.lease_id and "turn" in attempt:
            turn = attempt["turn"]
            if attempt.get("missing_context_refs"):
                summary["missing_context_refs"] = attempt["missing_context_refs"]
            if "local_verify" in attempt:
                summary["local_verify"] = attempt["local_verify"]
            if "join_verify" in attempt and lease.state in ("ABSORBED", "ESCALATED"):
                summary.update(verify=attempt["join_verify"], join_verify=attempt["join_verify"])
            if lease.state == "ABSORBED":
                group_ids = attempt.get("group_lease_ids")
                group_oid = attempt.get("group_landed_oid")
                if group_ids is None:
                    if landing.get("mode") == "absorb_group" and lease.lease_id in landing.get("lease_ids", ()):
                        group_ids = landing["lease_ids"]
                        group_oid = landing["landed_oid"]
                    else:
                        group_ids = [lease.lease_id]
                        group_oid = summary["landed_oid"]
                summary["group_lease_ids"] = list(group_ids)
                summary["group_landed_oid"] = group_oid
            if lease.state == "ESCALATED":
                if "failure_attribution" in attempt:
                    summary["failure_attribution"] = attempt["failure_attribution"]
                elif "local_verify" in attempt and not attempt["local_verify"]["ok"]:
                    lv = attempt["local_verify"]
                    summary["failure_attribution"] = {
                        "failure_class": "local_candidate_failure",
                        "tree_oid": attempt.get("pinned_oid") or lease.candidate_oid,
                        "failed_cmd": lv["command"],
                        "contributing_slices": [lease.slice_id],
                    }
            summary.update(worker_state=turn["worker_state"], summary=turn["summary"],
                           fence_ok=attempt.get("fence_ok"))
    return summary


def _live_instance(repo, state, target):
    data = _records.read_instance(state, _records.instance_path(state, target), unsealed_only=True)
    if data is None or g.ref_oid(repo, target) is None:
        return None
    if data.lease is not None:
        if data.lease.state != "ACTIVE":
            return None
        return data.record["instance_id"], data.lease.generation
    return data.record["instance_id"], None


def _is_live_run(run, current_instance):
    if run.get("merged_verified_sha") or current_instance is None:
        return False
    instance_id, generation = current_instance
    if run.get("instance_id") != instance_id:
        return False
    if generation is not None:
        return run.get("delegation_generation") == generation
    return "delegation_generation" not in run


def _run_state(run, current_instance):
    if run.get("merged_verified_sha"):
        return "merged"
    if not _is_live_run(run, current_instance):
        return "stale"
    if run.get("landed"):
        return "landed"
    if run.get("partial_landed"):
        return "partial"
    return "active"


@dataclass(frozen=True)
class _DelegationSummary:
    delegation_id: str
    generation: int
    parent_branch: str
    child_branch: str
    state: DelegationState
    write_scope: tuple[str, ...]
    frozen_draft_sha: str | None
    merged_oid: str | None
    takeover_oid: str | None
    open_child_leases: int
    unknown_child_leases: int


def _delegation_summary(lease, states):
    return _DelegationSummary(
        lease.delegation_id, lease.generation, lease.parent_branch, lease.child_branch,
        lease.state, lease.write_scope,
        lease.frozen_draft_sha, lease.merged_oid, lease.takeover_oid,
        len(states), states.count("UNKNOWN"),
    )


def _merged_at(path, receipt):
    if merged_at := receipt.get("merged_at"):
        return merged_at
    history = read_json(path.with_suffix(".history"))
    if not history or not all(receipt.get(key) and history.get(key)
                              for key in ("target_ref", "instance_id", "verified_sha")):
        return None
    if _journals._merge_owner(history) != _journals._merge_owner(receipt):
        return None
    return history.get("merged_at")


def _repository_history(repo, state, collect_leases):
    instances = {}
    total_merges = 0
    total_runs, recent = state.recent_runs(STATUS_RUNS_LIMIT)

    def run_summaries():
        for mtime_ns, run in recent:
            run_id, target = run["run_id"], run["target_ref"]
            collect_leases(run)
            if not run.get("merged_verified_sha") and target not in instances:
                instances[target] = _live_instance(repo, state, target)
            current_instance = instances.get(target)
            planned = run["planned_slices"]
            landed = run.get("landed") or run.get("partial_landed") or {}
            committed_heads = landed.get("slice_heads", {})
            yield (_is_live_run(run, current_instance), mtime_ns, run_id), {
                "run_id": run_id, "target_ref": target, "branch": short_branch_name(target),
                "child_wt": run["child_wt"], "base_sha": run["base_sha"],
                "goal": clip_utf8(run["goal"], STATUS_GOAL_PREVIEW_CHARS),
                "state": _run_state(run, current_instance),
                "planned_slices": planned[:STATUS_SLICE_PREVIEW_LIMIT], "total_slices": len(planned),
                "ready_slices": sum(bool(run["slices"].get(sid, {}).get("staged_oid") or sid in committed_heads)
                                    for sid in planned),
                "staged_slices": sum(bool(item.get("staged_oid")) for item in run["slices"].values()),
                "landed_oid": landed.get("landed_oid"), "merged_verified_sha": run.get("merged_verified_sha"),
            }

    def merge_summaries():
        nonlocal total_merges
        for path in scan(state.subdir(MERGES_SUBDIR), "*.json"):
            snapshot = read_json_with_mtime(path)
            if snapshot is None:
                continue
            mtime_ns, row = snapshot
            if "merged_child" in row:
                _snapshots.receipt_child(row)
            total_merges += 1
            merged_at = _merged_at(path, row)
            rank = str(merged_at or ""), mtime_ns, str(row.get("verified_sha") or "")
            yield rank, {
                "verified_sha": row.get("verified_sha"), "target_ref": row.get("target_ref"),
                "dest_ref": row.get("dest_ref", g.MAIN_REF),
                "main_after": row.get("main_after"), "merged_at": merged_at,
                "runs": row.get("run_ids", [])[:STATUS_SLICE_PREVIEW_LIMIT],
            }

    runs = [row for _, row in nlargest(STATUS_RUNS_LIMIT, run_summaries(), key=lambda entry: entry[0])]
    merges = [row for _, row in nlargest(STATUS_RUNS_LIMIT, merge_summaries(), key=lambda entry: entry[0])]
    return {"runs": runs, "total_runs": total_runs, "merges": merges, "total_merges": total_merges}


def _active_branches(repo, state, branch):
    if branch is None:
        snapshots = _snapshots.branch_snapshots(state)
    else:
        snapshots = (_snapshots.load_branch_snapshot(state, _records.child_ref(branch)),)
    for snapshot in snapshots:
        if snapshot is None or snapshot.merged_verified_sha:
            continue
        head = g.ref_oid(repo, snapshot.target_ref)
        if head is not None:
            yield snapshot, head


def _repository_status(repo, state, *, branch=None, include_history=True):
    active = list(_active_branches(repo, state, branch))
    branches = []
    result = {"branches": branches}
    if not active and not include_history:
        return result

    # A parent-only query still needs the open leases of its delegated children.
    leases = {(snapshot.target_ref, snapshot.instance_id): [] for snapshot, _ in active}
    parents = {snapshot.instance_id for snapshot, _ in active}
    deputies = [lease for lease in _records.effective_delegations(state)
                if lease.parent_instance_id in parents] if active else []
    for lease in deputies:
        leases.setdefault((_records.child_ref(lease.child_branch), lease.child_instance_id), [])

    def collect_leases(run):
        rows = leases.get((run["target_ref"], run.get("instance_id")))
        if rows is not None:
            rows.extend(asdict(lease) for lease in _lease_state.open_in_run(run))

    if include_history:
        result.update(_repository_history(repo, state, collect_leases))
    else:
        for run in state.hot_runs():
            collect_leases(run)
    if not active:
        return result

    delegations = {}
    for lease in deputies:
        children = leases[_records.child_ref(lease.child_branch), lease.child_instance_id]
        delegations.setdefault(lease.parent_instance_id, []).append(asdict(_delegation_summary(
            lease, [row["state"] for row in children],
        )))
    main = g.ref_oid(repo, g.MAIN_REF)
    for snapshot, head in active:
        target = snapshot.target_ref
        contract = snapshot.contract
        delegation = {}
        if contract.delegation_id:
            lease = _records.for_child(state, snapshot)
            delegation = {"delegation_id": lease.delegation_id, "delegation_state": lease.state}
        base = main if contract.base_ref == g.MAIN_REF else g.ref_oid(repo, contract.base_ref)
        branches.append({
            "branch": short_branch_name(target), "target_ref": target,
            "instance_id": snapshot.instance_id, "contract_version": snapshot.contract_version,
            "coordinator": snapshot.coordinator, "open_leases": leases[target, snapshot.instance_id],
            "delegations": delegations.get(snapshot.instance_id, []), **delegation,
            "frozen_model": contract.frozen_model, "max_effort": contract.max_effort,
            "max_attempts": contract.max_attempts, "max_parallel": contract.max_parallel,
            "deadline_ts": contract.deadline_ts,
            "head_sha": head, "main_base_sha": main, "configured": contract.configured,
            "base_ref": contract.base_ref, "base_sha": base,
            "plan": contract.plan, "goal": contract.goal, "gate": contract.gate, "protect": list(contract.protect),
            "review_status": _review.review_status(repo, snapshot, head, base),
            "latest_review": asdict(snapshot.reviews[-1]) if snapshot.reviews else None,
        })
    return result
