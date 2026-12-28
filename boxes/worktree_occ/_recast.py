"""Retire a settled draft without opening or modifying a legacy workspace."""

from pathlib import Path

from vocab import BbxError

from . import _budget, _git as g, _landing, _lease_state as leases, _rebase, _stage
from ._spec import latest, require_open, slice_base


def _validate(repo, state, run, sid, item, fence):
    path = g.worker_path(state, run["run_id"], sid)
    if item["slice_id"] != sid or item["wt_real"] != str(path) or path.resolve() != path:
        raise BbxError("recast", "WORKER_PATH_DENY", sid)
    snapshot = _landing._check_instance(state, run["target_ref"], run["instance_id"])
    if (item["spec"]["instance_id"] != run["instance_id"] or run.get("publication_leases")
            or run.get("prepared_oid") or item.get("lease") and item["lease"]["state"] != "ABORTED"):
        raise BbxError("recast", "LEASE_MISMATCH", sid)
    previous = latest(item)
    if previous and previous["state"] == "started" and previous.get("attempt_states"):
        if not previous.get("ended_at") and ("turn" not in previous or leases.result_unknown(previous["turn"])):
            raise BbxError("recast", "LEASE_REQUIRED", sid)
    if fence:
        fence(repo / ".git")
    return snapshot


def ready(repo, state, run, sid, item, fence):
    """Only a never-started initialization can become ready without a recast."""
    if item["ready"]:
        return
    require_open(run, item)
    snapshot = _validate(repo, state, run, sid, item, fence)
    recovery = item.get("recovery")
    if (item["ready"] is not False or item["rounds"] or item["attempts_used"] or item["session_id"]
            or item["head_sha"] != run["base_sha"] or item["base_sha"] != run["base_sha"]
            or "request" in run and (not recovery or recovery["state"] != "ESCALATED"
                or item.get("host_released") is not True
                or any(recovery[key] for key in ("pool_instance_id", "thread_id", "turn_id", "candidate_oid")))):
        raise BbxError("recast", "SLICE_NOT_READY", sid)
    item["ready"] = True
    return snapshot


def recast(repo, state, run, sid, reason, fence):
    if sid not in run["slices"]:
        raise BbxError("state", "SLICE_NOT_FOUND", sid)
    item = run["slices"][sid]
    _budget.require_idle(item)
    leases.prepare_manual(run, item)
    pending = item["pending_recast"]
    rebase = item["pending_rebase"]
    require_open(run, item, recast=True, rebase=bool(rebase))
    if item["ready"]:
        snapshot = _validate(repo, state, run, sid, item, fence)
    else:
        snapshot = ready(repo, state, run, sid, item, fence)
    rid = run["run_id"]
    if rebase:
        _rebase.validate_pending(repo, run, item, discard=True)
    source = _stage.recast_source(repo, run, item)
    staged = source and source["pinned_oid"]
    if pending:
        archive = Path(pending["archive"]) if pending["archive"] else None
        if (pending["previous_head_sha"] != item["head_sha"] or pending.get("old_staged_oid") != staged
                or pending.get("old_staged_round_id") != item["staged_round_id"]
                or (pending["previous_head_source"] == "imported_ref"
                    and g.ref_oid(repo, g.imported_ref(rid, sid)) != pending["previous_head_sha"])
                or pending["previous_head_source"] not in ("imported_ref", "ledger")
                or archive and (archive.parent != Path(item["wt_real"]).parent
                                or not archive.name.startswith(".recast-") or archive.is_symlink())):
            raise BbxError("recast", "RECAST_INTERRUPTED", sid)
    else:
        imported = g.ref_oid(repo, g.imported_ref(rid, sid))
        pending = {"archive": None, "reason": reason, "previous_head_sha": item["head_sha"],
                   "previous_head_source": "imported_ref" if imported == item["head_sha"] else "ledger"}
        if staged:
            if target := _stage.retirement_target(repo, run, item, source):
                pending["replay_failure"] = _rebase.require_unreplayable(
                    repo, run, item, source, target, snapshot.contract.protect)
            pending.update(old_staged_oid=staged, old_staged_round_id=item["staged_round_id"])
            item["pending_recast"] = pending
            leases.save_run(state, run)
    if staged:
        _stage.retire(repo, run, item, staged)
    if rebase:
        pending["abandoned_rebase"] = rebase
    previous = latest(item)
    if previous and previous["state"] == "started":
        previous.update(state="finished", ok=False, reason="SLICE_RECAST")
    item.setdefault("workspace_generation", item["generation"])
    item.update(pending_recast=None, pending_rebase=None, head_sha=slice_base(run, item), session_id=None,
                generation=item["generation"] + 1,
                recast_after_round_id=previous["round_id"] if previous else None)
    item.setdefault("recasts", []).append(pending)
    leases.save_run(state, run)
    return {"run_id": rid, "slice_id": sid, "head_sha": item["head_sha"], **pending}
