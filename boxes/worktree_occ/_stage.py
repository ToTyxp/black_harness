"""Durable staging and round receipts."""

from vocab import BbxError

from . import _candidate_tree as candidate, _git as g, _lease_state as leases
from ._spec import _require_run_open, item_for, latest, require_open


def checked_stage(repo, run, item):
    staged, pending = item["staged_oid"], item["pending_stage"]
    ref = g.staged_ref(run["run_id"], item["slice_id"])
    oid = g.ref_oid(repo, ref)
    expected = staged or pending
    valid_refs = (None, pending) if pending else (staged,)
    if staged and pending or oid not in valid_refs or expected and expected != item["head_sha"]:
        raise BbxError("stage", "STAGE_SHA_MISMATCH", ref)
    return expected


def retire(repo, run, item, expected):
    """Only the journaled ref can disappear between the journal write and final snapshot."""
    ref = g.staged_ref(run["run_id"], item["slice_id"])
    actual = g.ref_oid(repo, ref)
    if expected != (item["staged_oid"] or item["pending_stage"]) or actual not in (None, expected):
        raise BbxError("stage", "STAGE_SHA_MISMATCH", ref)
    if actual:
        g.git(repo, "update-ref", "--no-deref", "-d", ref, actual)
    item.update(staged_oid=None, staged_round_id=None, pending_stage=None)


def receipt(repo, state, run_id, sid, result, auto_stage):
    if result["ok"] and auto_stage:
        try:
            result = {**result, **stage(repo, state, run_id, sid)}
        except BbxError as exc:
            result = {**result, "ok": False, "staged": False, "reason": exc.code, "stage_error": exc.to_payload()}
    return {"run_id": run_id, "slice_id": sid, **result}


def stage(repo, state, run_id, sid):
    # The caller holds the slice lock. The pending record survives a crash between ref and state writes.
    run = state.run(run_id)
    item = item_for(run, sid)
    if item["pending_recast"]:
        raise BbxError("stage", "RECAST_INTERRUPTED", sid)
    if item.get("pending_rebase"):
        raise BbxError("stage", "REBASE_INTERRUPTED", sid)
    staged = item["staged_oid"]
    ref = g.staged_ref(run_id, sid)
    if staged is None:
        _require_run_open(run, phase="stage")
        attempt = latest(item)
        pending = item["pending_stage"]
        if not pending:
            require_open(run, item)
            if not attempt or not attempt.get("ok"):
                raise BbxError("stage", "NO_VERIFIED_ROUND", sid)
            if attempt["pinned_oid"] != item["head_sha"]:
                raise BbxError("stage", "NO_VERIFIED_ROUND", sid)
            if attempt["spec_version"] != item["spec_version"]:
                raise BbxError("stage", "SPEC_VERSION_CONFLICT", sid)
            pending = attempt["pinned_oid"]
        if (not attempt.get("ok") or pending != attempt["pinned_oid"] or pending != item["head_sha"]
                or attempt["spec_version"] != item["spec_version"]):
            raise BbxError("stage", "NO_VERIFIED_ROUND", sid)
        candidate.audit(repo, run, item, attempt)
        if not item["pending_stage"]:
            item["pending_stage"] = pending
            leases.save_run(state, run)
        g.publish_ref(repo, ref, pending)
        item.update(staged_oid=pending, staged_round_id=attempt["round_id"], pending_stage=None)
        leases.save_run(state, run)
        staged = pending
    if run["landed"] is None and g.ref_oid(repo, ref) != staged:
        raise BbxError("stage", "STAGE_SHA_MISMATCH", ref)
    return {"ok": True, "run_id": run_id, "slice_id": sid, "staged": True, "staged_oid": staged,
            "staged_ref": ref, "round_id": item["staged_round_id"]}
