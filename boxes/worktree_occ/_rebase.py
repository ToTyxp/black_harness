"""Journal target replay until its replacement commit has been persisted and audited."""

from pathlib import Path

from vocab import BbxError, parse_commit_oid

from . import _candidate_tree as candidate, _git as g, _landing, _lease_state as leases, _stage
from ._spec import pending_rebase, slice_base


def _replay_target(repo, item, target, attempt, manifest, protect):
    """Check the clean part of a mixed replay before budgeting any conflict resolution."""
    base, source = attempt["base_sha"], attempt["pinned_oid"]
    scope = item["spec"]["scope"]
    tree, conflicts = _landing._replay(repo, target, base, source, scope, rebase_manifest=manifest)
    paths = {row["path"] for row in conflicts}
    deliverables = candidate.replay_manifest(repo, target, tree, manifest, paths, scope)
    _stage.check_protection(repo, item["slice_id"], target, tree, protect)
    return tree, conflicts, deliverables


def _replay(repo, run, item, target, base, source, protect):
    sid = item["slice_id"]
    result = {}
    if source != base:
        original = next((a for a in reversed(item["rounds"]) if a.get("pinned_oid") == source
                         and a.get("fence_ok") and a["base_sha"] == base), None)
        if not original:
            raise BbxError("rebase", "CANDIDATE_MISMATCH", sid)
        candidate.audit(repo, run, item, original)
        manifest = candidate.owner(item, original)["turn"]["deliverables"]
        tree, conflicts, deliverables = _replay_target(repo, item, target, original, manifest, protect)
        paths = {row["path"] for row in conflicts}
        # Context packing pins only the resolved paths anew against the target.
        result["dynamic_read_pins"] = []
        candidate.inherit_pins(result, original, resolved=paths)
        result["prior_deliverables"] = deliverables
        if conflicts:
            result.update(rebase_conflicts=conflicts, conflict_tree=tree)
        else:
            result.update(replay_tree=tree)
    return result


def _require_advance(base, target):
    if target == base:
        raise BbxError("rebase", "REBASE_TARGET_UNCHANGED", target)


def _matches_source(item, pending, discard):
    if "old_staged_oid" not in pending:
        return pending["old_head_sha"] == item["head_sha"]
    generation, version = pending.get("generation"), pending.get("spec_version")
    if (type(generation) is not int or type(version) is not int or generation < 2 or version < 1
            or pending["old_staged_oid"] != (item["staged_oid"] or item["pending_stage"])):
        return False
    if not _stage.matches_rebase_spec(pending, item) and not (discard and version < item["spec_version"]):
        return False
    if generation == item["generation"]:
        return pending["old_head_sha"] == item["head_sha"]
    # A stable recast resets HEAD and advances the generation without closing this journal.
    count = item["generation"] - generation
    history = item.get("recasts", ())
    return (discard and not pending["old_staged_oid"] and 0 < count <= len(history)
            and item["head_sha"] == pending["old_base_sha"]
            and history[-count]["previous_head_sha"] == pending["old_head_sha"]
            and item.get("recast_after_round_id") in {
                row["round_id"] for row in item["rounds"] if row.get("generation") == generation})


def validate_pending(repo, run, item, *, discard=False):
    pending = pending_rebase(item)
    sid = item["slice_id"]
    base = slice_base(run, item)
    target = parse_commit_oid(pending["target_tip"], phase="rebase")
    if (pending["old_base_sha"] != base or not _matches_source(item, pending, discard)
            or target == base or not g.ancestor(repo, base, target)):
        raise BbxError("rebase", "REBASE_INTERRUPTED", sid)
    if "old_staged_oid" not in pending:
        # The stable writer journals before removing its staged ref and moving the draft.
        archive = Path(item["wt_real"]).parent / f".recast-{sid}-g{item['generation']}"
        if (not discard or pending["archive"] != str(archive) or archive.is_symlink()
                or pending["session_id"] != item["session_id"] or pending["patch_exported"] is not False):
            raise BbxError("rebase", "REBASE_INTERRUPTED", sid)
    return target


def prepare(repo, run, item, snapshot):
    protect = _landing.publication_protection(run, snapshot)
    base, source = slice_base(run, item), item["head_sha"]
    pending = pending_rebase(item)
    if pending:
        target = validate_pending(repo, run, item)
        if previous := _stage.resume_export(repo, run, item):
            _stage.check_protection(repo, item["slice_id"], target, previous["pinned_oid"], protect)
            return dict(replay_tree=g.line(repo, "rev-parse", previous["pinned_oid"] + "^{tree}"),
                        prior_deliverables=previous["turn"]["deliverables"],
                        dynamic_read_pins=list(previous["dynamic_read_pins"]))
    else:
        target = g.ref_oid(repo, run["target_ref"])
        if not target or not g.ancestor(repo, base, target):
            raise BbxError("rebase", "INVALID_REBASE_TARGET", run["target_ref"])
        _require_advance(base, target)
        staged = _stage.checked_stage(repo, run, item)
        item["generation"] += 1
        item["pending_f3_rebase"] = dict(old_base_sha=base, old_head_sha=source, target_tip=target,
                                         old_staged_oid=staged, generation=item["generation"],
                                         spec_version=item["spec_version"], spec_sha256=leases.digest(item["spec"]))
    return _replay(repo, run, item, target, base, source, protect)


def finish(repo, run, item, attempt):
    pending = pending_rebase(item)
    if not attempt.get("fence_ok") or not attempt.get("pinned_oid"):
        return
    if pending["target_tip"] != attempt["base_sha"] or attempt["pinned_oid"] != attempt["head_sha"]:
        raise BbxError("rebase", "CANDIDATE_MISMATCH", item["slice_id"])
    _stage.retire(repo, run, item, pending["old_staged_oid"])
    item.setdefault("rebases", []).append(pending)
    item.update(base_sha=attempt["base_sha"], head_sha=attempt["head_sha"], pending_f3_rebase=None)
