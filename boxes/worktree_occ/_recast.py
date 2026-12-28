"""Retire a settled draft without opening or modifying a legacy workspace."""

from pathlib import Path

from vocab import BbxError

from . import _budget, _candidate_tree as candidate, _git as g, _landing, _lease_state as leases, _rebase, _stage
from ._spec import latest, pending_rebase, require_open, slice_base


def _validate(repo, state, run, sid, item, fence):
    path = g.worker_path(state, run["run_id"], sid)
    if item["slice_id"] != sid or item["wt_real"] != str(path) or path.resolve() != path:
        raise BbxError("recast", "WORKER_PATH_DENY", sid)
    _landing._check_instance(state, run["target_ref"], run["instance_id"])
    if (item["spec"]["instance_id"] != run["instance_id"] or run.get("publication_leases")
            or run.get("prepared_oid") or item.get("lease") and item["lease"]["state"] != "ABORTED"):
        raise BbxError("recast", "LEASE_MISMATCH", sid)
    previous = latest(item)
    if previous and previous["state"] == "started" and previous.get("attempt_states"):
        if not previous.get("ended_at") and ("turn" not in previous or leases.result_unknown(previous["turn"])):
            raise BbxError("recast", "LEASE_REQUIRED", sid)
    if fence:
        fence(repo / ".git")


def ready(repo, state, run, sid, item, fence):
    """Only a never-started initialization can become ready without a recast."""
    if item["ready"]:
        return
    require_open(run, item)
    _validate(repo, state, run, sid, item, fence)
    recovery = item.get("recovery")
    if (item["ready"] is not False or item["rounds"] or item["attempts_used"] or item["session_id"]
            or item["head_sha"] != run["base_sha"] or item["base_sha"] != run["base_sha"]
            or "request" in run and (not recovery or recovery["state"] != "ESCALATED"
                or item.get("host_released") is not True
                or any(recovery[key] for key in ("pool_instance_id", "thread_id", "turn_id", "candidate_oid")))):
        raise BbxError("recast", "SLICE_NOT_READY", sid)
    item["ready"] = True


def _record(repo, run, item, reason):
    imported = g.ref_oid(repo, g.imported_ref(run["run_id"], item["slice_id"]))
    return {"archive": None, "reason": reason, "previous_head_sha": item["head_sha"],
            "previous_head_source": "imported_ref" if imported == item["head_sha"] else "ledger"}


def _reset(run, item, pending, interruption):
    previous = latest(item)
    if previous and previous["state"] == "started":
        previous.update(state="finished", ok=False, reason=interruption)
    item.update(pending_recast=None, pending_rebase=None, pending_f3_rebase=None,
                head_sha=slice_base(run, item), session_id=None,
                generation=item["generation"] + 1,
                recast_after_round_id=previous["round_id"] if previous else None)
    item.setdefault("recasts", []).append(pending)


def supersede_legacy(repo, run, item, value):
    """Stable recovery can reimport an interrupted export or reverify HEAD without checking edits."""
    if not candidate.edits_changed(item["spec"], value):
        return
    previous = latest(item)
    for row in reversed(item["rounds"]):
        if "dynamic_read_pins" in row or not row.get("pinned_oid"):
            continue
        if row["pinned_oid"] != item["head_sha"] and not (row is previous and row["state"] == "started"):
            continue
        if "dynamic_read_pins" in candidate.exporter(item, row):
            return
        _budget.require_idle(item)
        _stage.checked_stage(repo, run, item)
        candidate.audit_retirement(repo, run, item, row)
        reason = "SUPERSEDED_LEGACY_CANDIDATE"
        _reset(run, item, _record(repo, run, item, reason), reason)
        return


def recast(repo, state, run, sid, reason, fence):
    if sid not in run["slices"]:
        raise BbxError("state", "SLICE_NOT_FOUND", sid)
    item = run["slices"][sid]
    _budget.require_idle(item)
    leases.prepare_manual(run, item)
    pending = item["pending_recast"]
    rebase = pending_rebase(item)
    require_open(run, item, recast=True, rebase=bool(rebase))
    if item["ready"]:
        _validate(repo, state, run, sid, item, fence)
    else:
        ready(repo, state, run, sid, item, fence)
    rid = run["run_id"]
    if rebase:
        _rebase.validate_pending(repo, run, item, discard=True)
    staged, imported = _stage.recast_source(repo, run, item)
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
        pending = _record(repo, run, item, reason)
        if staged:
            pending.update(old_staged_oid=staged, old_staged_round_id=item["staged_round_id"])
            item["pending_recast"] = pending
            leases.save_run(state, run)
    if staged:
        _stage.retire(repo, run, item, staged)
    if rebase:
        pending["abandoned_rebase"] = rebase
        if imported:
            pending["abandoned_imported_oid"] = imported
    _reset(run, item, pending, "SLICE_RECAST")
    leases.save_run(state, run)
    return {"run_id": rid, "slice_id": sid, "head_sha": item["head_sha"], **pending}
