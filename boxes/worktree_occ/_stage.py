"""Durable staging and round receipts."""

from vocab import BbxError

from . import _candidate_tree as candidate, _git as g, _lease_state as leases
from ._snapshots import read_pins
from ._spec import _require_run_open, item_for, latest, pending_rebase, require_open, slice_base
from .hooks.rules import check_changes


def checked_stage(repo, run, item, *, retiring=False):
    staged, pending = item["staged_oid"], item["pending_stage"]
    ref = g.staged_ref(run["run_id"], item["slice_id"])
    oid = g.ref_oid(repo, ref)
    expected = staged or pending
    valid_refs = (None, expected) if pending or retiring else (staged,)
    if staged and pending or oid not in valid_refs or expected and expected != item["head_sha"]:
        raise BbxError("stage", "STAGE_SHA_MISMATCH", ref)
    return expected


def check_pins(repo, tip, item, attempt):
    if recovery := item.get("recovery"):
        read_pins(repo, tip, recovery["read_pins"])
    read_pins(repo, tip, candidate.require_pins(attempt))


def check_protection(repo, sid, parent, tree, protect):
    """Check the actual source or replay delta against the live branch rules."""
    if not protect:
        return
    try:
        check_changes(candidate.changes(repo, parent, tree), {"allowed": ("**",), "protected": protect},
                      lambda *args, **kwargs: g.output(repo, *args, **kwargs), tree_oid=tree)
    except ValueError as exc:
        raise BbxError("land", "GIT_FENCE_DENY",
                       f"{exc}. Redispatch slice {sid} with current protection.") from exc


def _check_source(run, item, oid, pending):
    generation = pending["generation"] - 1 if pending and "old_staged_oid" in pending else item["generation"]
    attempt = next((a for a in reversed(item["rounds"]) if a.get("generation") == generation), None)
    if (not attempt or not attempt["ok"] or not attempt["fence_ok"] or attempt["state"] != "finished"
            or attempt.get("owner_pid") or not attempt.get("ended_at")
            or attempt["base_sha"] != slice_base(run, item) or attempt["spec"] != item["spec"]
            or attempt["spec_version"] != item["spec_version"] or attempt["full_commits"] != [oid]
            or attempt["pinned_oid"] != oid or item["head_sha"] != oid
            or item["staged_round_id"] != (attempt["round_id"] if item["staged_oid"] else None)):
        raise BbxError("recast", "STAGED_CHAIN_MISMATCH", item["slice_id"])
    return attempt


def spec_follows(previous, row):
    version = row["spec_version"]
    return (type(version) is int and type(previous["spec_version"]) is int and 0 < previous["spec_version"] <= version
            and row["spec"]["instance_id"] == previous["spec"]["instance_id"]
            and (version > previous["spec_version"] or row["spec"] == previous["spec"]))


def matches_rebase_spec(pending, row):
    return (row["spec_version"] == pending.get("spec_version")
            and leases.digest(row["spec"]) == pending.get("spec_sha256"))


def matches_rebase_round(pending, row):
    return ("old_staged_oid" in pending and row.get("generation") == pending.get("generation")
            and row["dispatch_kind"] == "worker" and matches_rebase_spec(pending, row)
            and row["base_sha"] == pending["target_tip"]
            and row["expected_head_sha"] == row["base_sha"])


def _is_pending_export(item, row, *, retiring=False):
    return (matches_rebase_round(pending_rebase(item), row) and candidate.is_export(row)
            and (retiring or row["generation"] == item["generation"]
                 and row["spec_version"] == item["spec_version"] and row["spec"] == item["spec"]))


def _matches_import(item, base, head, imported):
    if head != base:
        return imported == head
    # A recast resets HEAD but leaves its audited import for GC.
    return imported is None or imported in candidate.retired_imports(item)


def pending_export(repo, run, item, *, retiring=False):
    """A later interrupted replay need not have reached export itself."""
    sid = item["slice_id"]
    imported = g.ref_oid(repo, g.imported_ref(run["run_id"], sid))
    pending = pending_rebase(item)
    head = pending["old_head_sha"] if pending else item["head_sha"]
    if _matches_import(item, slice_base(run, item), head, imported):
        return None
    if pending and imported:
        for row in reversed(item["rounds"]):
            if row.get("pinned_oid") == imported and _is_pending_export(item, row, retiring=retiring):
                if retiring:
                    candidate.audit_export_retirement(repo, run, item, row)
                else:
                    candidate.audit(repo, run, item, row)
                return row
    raise BbxError("recast", "STAGED_CHAIN_MISMATCH", sid)


def import_candidate(repo, run, item, attempt):
    if pending_rebase(item) and not _is_pending_export(item, attempt):
        raise BbxError("rebase", "CANDIDATE_MISMATCH", item["slice_id"])
    result = candidate.audit(repo, run, item, attempt)
    g.publish_ref(repo, g.imported_ref(run["run_id"], item["slice_id"]), attempt["pinned_oid"])
    return result


def resume_export(repo, run, item):
    """The last export can be durable even when the imported ref still names its predecessor."""
    imported = pending_export(repo, run, item)
    row = latest(item)
    if row and row.get("pinned_oid") and row.get("fence_ok") is None and row["state"] == "finished":
        row.update(import_candidate(repo, run, item, row))
        return row
    return imported


def _unchanged_head(row, base, head):
    """A failed dispatch or interrupted reuse can leave the preceding import in place."""
    if (row["base_sha"] != base or row["expected_head_sha"] != head or row.get("fence_ok")
            or row.get("pinned_oid") not in (None, head) or row.get("candidate_round_id") == row["round_id"]):
        return False
    if row["state"] == "started":
        return not row.get("ok") and ("head_sha" not in row or row["head_sha"] == head)
    return (row["state"] == "finished" and row["ok"] is False and row["head_sha"] == head
            and row.get("ended_at") and "owner_pid" not in row)


def interrupted_import(repo, run, item):
    """Walk back to the most recent new export without crossing a reset or another import."""
    imported = g.ref_oid(repo, g.imported_ref(run["run_id"], item["slice_id"]))
    base, head = slice_base(run, item), item["head_sha"]
    if _matches_import(item, base, head, imported):
        return None
    rounds, following, generation = item["rounds"], item, item["generation"]
    for index in reversed(range(len(rounds))):
        row = rounds[index]
        if (not imported or row["round_id"] != f"r{index + 1}" or row["round_id"] == item.get("recast_after_round_id")
                or type(row["generation"]) is not int or row["generation"] != generation
                or row["state"] == "started" and following is not item or not spec_follows(row, following)):
            break
        if row.get("pinned_oid") == imported:
            if index and not spec_follows(rounds[index - 1], row):
                break
            return candidate.audit_interrupted_export(repo, run, item, row, phase="recast")
        if not _unchanged_head(row, base, head):
            break
        following = row
        # Manual recovery of a ticket advances once per new dispatch.
        generation -= int("recovery" in item)
    raise BbxError("recast", "STAGED_CHAIN_MISMATCH", item["slice_id"])


def rebase_source(repo, run, item):
    staged = checked_stage(repo, run, item)
    if staged:
        _check_source(run, item, staged, None)
    if interrupted_import(repo, run, item):
        raise BbxError("rebase", "CANDIDATE_REBUILD_REQUIRED", item["slice_id"])
    return staged


def recast_source(repo, run, item, rebase):
    """Prove the staged source and imported ref before considering withdrawal."""
    retiring = bool(item["pending_recast"] or rebase)
    oid = checked_stage(repo, run, item, retiring=retiring)
    if not oid and not rebase:
        return None, interrupted_import(repo, run, item)
    attempt = _check_source(run, item, oid, rebase) if oid else None
    imported = pending_export(repo, run, item, retiring=True)
    if attempt:
        candidate.audit_retirement(repo, run, item, attempt)
    return oid, imported and imported["pinned_oid"]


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
    if pending_rebase(item):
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
        checked_stage(repo, run, item)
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
