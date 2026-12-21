"""Read-only run, merge and branch summaries."""

from dataclasses import asdict
from datetime import datetime, timezone
from heapq import nlargest
import os
from pathlib import Path

from contracts.ports.observer_contract import (
    SHORT_TEXT_MAX_CHARS, ObserverDelegation, ObserverLease, ObserverMerge, ObserverRun, ObserverWorktreeStatus,
)
from contracts.ports.worktree_contract import (
    OPEN_LEASE_STATES, STATUS_GOAL_PREVIEW_CHARS, STATUS_RUNS_LIMIT, STATUS_SLICE_PREVIEW_LIMIT,
)
from vocab import DELEGATIONS_SUBDIR, MERGES_SUBDIR, RUN_LOCKS_SUBDIR, BbxError, short_branch_name

from . import _delivery as delivery, _git as g, _lease_state, _records, _review
from ._state import read_json_with_mtime


def _is_live_run(run, current_instance):
    return (not run.get("merged_verified_sha") and current_instance is not None
            and run.get("instance_id") == current_instance)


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


def _short_text(value):
    # JavaScript counts UTF-16 code units. Drop a split trailing surrogate.
    limit = SHORT_TEXT_MAX_CHARS
    preview = value[:limit].replace("\0", "\ufffd")
    return preview.encode("utf-16-le", errors="replace")[:2 * limit].decode("utf-16-le", errors="ignore")


def _delegation_summary(lease, states, *, write_scope):
    return ObserverDelegation(
        lease.delegation_id, lease.generation, lease.parent_branch, lease.child_branch,
        lease.state, write_scope,
        lease.frozen_draft_sha, lease.merged_oid, lease.takeover_oid,
        len(states), states.count("UNKNOWN"),
    )


def _repository_status(repo, state):
    instances = {}
    leases = {}
    total_runs = total_merges = 0

    def run_summaries():
        nonlocal total_runs
        for mtime_ns, run in state.iter_records_with_mtime(RUN_LOCKS_SUBDIR):
            total_runs += 1
            run_id, target = run["run_id"], run["target_ref"]
            for lease in _lease_state.open_in_run(run):
                leases.setdefault(target, []).append(asdict(lease))
            if not run.get("merged_verified_sha") and target not in instances:
                instances[target] = _records.instance(state, target)
            current_instance = instances.get(target)
            planned = run["planned_slices"]
            landed = run.get("landed") or run.get("partial_landed") or {}
            yield (_is_live_run(run, current_instance), mtime_ns, run_id), {
                "run_id": run_id, "target_ref": target, "branch": short_branch_name(target),
                "child_wt": run["child_wt"], "base_sha": run["base_sha"],
                "goal": run["goal"][:STATUS_GOAL_PREVIEW_CHARS], "state": _run_state(run, current_instance),
                "planned_slices": planned[:STATUS_SLICE_PREVIEW_LIMIT], "total_slices": len(planned),
                "staged_slices": sum(bool(item.get("staged_oid")) for item in run["slices"].values()),
                "landed_oid": landed.get("landed_oid"), "merged_verified_sha": run.get("merged_verified_sha"),
            }

    def merge_summaries():
        nonlocal total_merges
        for mtime_ns, row in state.iter_records_with_mtime(MERGES_SUBDIR):
            if "merged_child" in row:
                delivery.receipt_child(row)
            total_merges += 1
            rank = str(row.get("merged_at") or ""), mtime_ns, str(row.get("verified_sha") or "")
            yield rank, {
                "verified_sha": row.get("verified_sha"), "target_ref": row.get("target_ref"),
                "dest_ref": row.get("dest_ref", g.MAIN_REF),
                "main_after": row.get("main_after"), "merged_at": row.get("merged_at"),
                "runs": row.get("run_ids", [])[:STATUS_SLICE_PREVIEW_LIMIT],
            }

    runs = [row for _, row in nlargest(STATUS_RUNS_LIMIT, run_summaries(), key=lambda entry: entry[0])]
    merges = [row for _, row in nlargest(STATUS_RUNS_LIMIT, merge_summaries(), key=lambda entry: entry[0])]
    branches = []
    delegations = {}
    for record in state.records(DELEGATIONS_SUBDIR):
        lease = _records.decode(record)
        children = leases.get(delivery.child_ref(lease.child_branch), ())
        delegations.setdefault(lease.parent_instance_id, []).append(asdict(_delegation_summary(
            lease, [row["state"] for row in children if row["instance_id"] == lease.child_instance_id],
            write_scope=lease.write_scope,
        )))
    main = g.ref_oid(repo, g.MAIN_REF)
    for snapshot in delivery.branch_snapshots(state):
        target = snapshot.target_ref
        if snapshot.merged_verified_sha or (head := g.ref_oid(repo, target)) is None:
            continue
        contract = snapshot.contract
        delegation = {}
        if contract.delegation_id:
            lease = _records.for_child(state, snapshot)
            delegation = {"delegation_id": lease.delegation_id, "delegation_state": lease.state}
        base = main if contract.base_ref == g.MAIN_REF else g.ref_oid(repo, contract.base_ref)
        branches.append({
            "branch": short_branch_name(target), "target_ref": target,
            "instance_id": snapshot.instance_id, "contract_version": snapshot.contract_version,
            "coordinator": snapshot.coordinator, "open_leases": leases.get(target, []),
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
    return {"runs": runs, "total_runs": total_runs, "merges": merges, "total_merges": total_merges,
            "branches": branches}


def _observer_time(value, mtime_ns):
    if value:
        if not isinstance(value, str):
            raise ValueError("Invalid timestamp")
        return value
    seconds, nanos = divmod(mtime_ns, 1_000_000_000)
    return datetime.fromtimestamp(seconds, timezone.utc).replace(microsecond=nanos // 1000).isoformat()


def _observer_lease(lease):
    if lease is None:
        return None
    if not isinstance(lease, dict) or not isinstance(lease.get("state"), str):
        raise ValueError("Invalid lease state")
    if lease["state"] not in OPEN_LEASE_STATES:
        return None
    if not isinstance(lease.get("lease_id"), str) or not lease["lease_id"]:
        raise ValueError("Missing lease identity")
    if (not all(isinstance(lease.get(key), str) for key in ("branch", "instance_id", "run_id", "slice_id"))
            or type(lease.get("generation")) is not int):
        raise ValueError("Invalid lease binding")
    state = lease["state"]
    if state == "ACTIVE":
        pid = lease.get("job_pid")
        try:
            if type(pid) is not int or pid <= 0:
                raise ProcessLookupError
            os.kill(pid, 0)
        except (ProcessLookupError, OverflowError):
            state = "UNKNOWN"
        except PermissionError:
            pass
    return lease["instance_id"], ObserverLease(
        lease["lease_id"], state, lease["branch"], lease["run_id"], lease["slice_id"], lease["generation"],
    )


def _observer_run(run, mtime_ns):
    slices = run.get("slices", {})
    planned = run.get("planned_slices", [])
    publications = run.get("publication_leases", [])
    goal = run.get("goal", "")
    if (not isinstance(slices, dict) or not isinstance(planned, list)
            or not isinstance(publications, list) or not isinstance(goal, str)):
        raise ValueError("Invalid run summary")
    landed, partial = run.get("landed"), run.get("partial_landed")
    landing = landed or partial or {}
    if not isinstance(landing, dict) or not all(isinstance(item, dict) for item in slices.values()):
        raise ValueError("Invalid run details")
    timestamp = landing.get("ts") or run.get("updated_at") or run.get("ts")
    row = {
        "run_id": run["run_id"], "goal": _short_text(goal),
        "staged_slices": sum(bool(item.get("staged_oid")) for item in slices.values()),
        "total_slices": len(planned or slices),
        "last_event": "batch_landed" if landed else "batch_partial_landed" if partial else "run_active",
        "updated_at": _observer_time(timestamp, mtime_ns),
    }
    # Only the run snapshot binds leases to job hosts. The index can outlive either.
    leases = [item.get("lease") for item in slices.values()]
    leases.extend(publications)
    return ObserverRun(**row), [entry for lease in leases if (entry := _observer_lease(lease))]


def _observer_merge(record, mtime_ns):
    row = {key: record[key] for key in ("verified_sha", "target_ref", "main_after") if key in record}
    if not all(isinstance(value, str) for value in row.values()):
        raise ValueError("Invalid merge summary")
    if "run_ids" in record:
        ids = record["run_ids"]
        if not isinstance(ids, list) or not all(isinstance(item, str) for item in ids):
            raise ValueError("Invalid merge run IDs")
        row["run_ids"] = tuple(ids)
    if not row:
        raise ValueError("Missing merge identity")
    row["merged_at"] = _observer_time(record.get("merged_at"), mtime_ns)
    return ObserverMerge(**row)


def _observer_status(repo, limit):
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("limit must be between 1 and 100")
    if repo is None:
        return ObserverWorktreeStatus()
    metadata = Path(repo) / ".git"
    if metadata.is_symlink():
        return ObserverWorktreeStatus(repo_error="GIT_METADATA_SYMLINK")
    if not metadata.exists():
        return ObserverWorktreeStatus()
    try:
        _, state = g.repository(repo)
    except BbxError as exc:
        return ObserverWorktreeStatus(repo_error=exc.code)

    corrupt = {RUN_LOCKS_SUBDIR: 0, MERGES_SUBDIR: 0, DELEGATIONS_SUBDIR: 0}
    open_leases = []
    child_states = {}

    def summaries(name):
        for path in sorted(state.subdir(name).glob("*.json")):
            try:
                if path.is_symlink() or (snapshot := read_json_with_mtime(path)) is None:
                    continue
                mtime_ns, record = snapshot
                if name == RUN_LOCKS_SUBDIR:
                    if record.get("run_id") != path.stem:
                        raise ValueError("Mismatched run identity")
                    row, leases = _observer_run(record, mtime_ns)
                    for identity, entry in leases:
                        open_leases.append(entry)
                        child_states.setdefault((entry.branch, identity), []).append(entry.state)
                    yield (row.updated_at, mtime_ns), row
                elif name == DELEGATIONS_SUBDIR:
                    lease = _records.decode(record)
                    if lease.delegation_id != path.stem:
                        raise ValueError("Mismatched delegation identity")
                    states = child_states.get((lease.child_branch, lease.child_instance_id), ())
                    yield (lease.state == "ACTIVE", mtime_ns), _delegation_summary(
                        lease, states, write_scope=tuple(map(_short_text, lease.write_scope)),
                    )
                else:
                    row = _observer_merge(record, mtime_ns)
                    yield (row.merged_at, mtime_ns), row
            except (BbxError, OSError, KeyError, ValueError, OverflowError, RecursionError):
                corrupt[name] += 1

    def top(name):
        return tuple(row for _, row in nlargest(limit, summaries(name), key=lambda item: item[0]))

    # Scan all runs before limiting leases or counting children for each delegation.
    runs = top(RUN_LOCKS_SUBDIR)
    merges = top(MERGES_SUBDIR)
    delegations = top(DELEGATIONS_SUBDIR)
    open_leases.sort(key=lambda row: row.state != "UNKNOWN")
    return ObserverWorktreeStatus(
        runs=runs, merges=merges, leases=tuple(open_leases[:limit]), delegations=delegations,
        corrupt_runs=corrupt[RUN_LOCKS_SUBDIR], corrupt_merges=corrupt[MERGES_SUBDIR],
        corrupt_delegations=corrupt[DELEGATIONS_SUBDIR],
    )
