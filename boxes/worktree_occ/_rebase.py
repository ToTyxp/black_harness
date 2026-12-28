"""Journal target replay until its replacement commit has been persisted and audited."""

from pathlib import Path

from vocab import BbxError, parse_commit_oid

from . import _budget, _candidate_tree as candidate, _git as g, _landing, _stage
from ._spec import latest, slice_base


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


def require_unreplayable(repo, run, item, attempt, snapshot):
    """Only a proven publication or resolution failure releases an audited stage."""
    sid = item["slice_id"]
    base, source = attempt["base_sha"], attempt["pinned_oid"]
    target = g.ref_oid(repo, run["target_ref"])
    if not target:
        raise BbxError("recast", "TARGET_BRANCH_MISSING", run["target_ref"])
    # Source ownership failures never count as evidence against the target.
    manifest = candidate.owner(item, attempt)["turn"]["deliverables"]
    try:
        protect = _landing.publication_protection(run, snapshot)
        _stage.check_pins(repo, target, item, attempt)
        _stage.check_protection(repo, sid, base, source, protect)
        if target != base and g.ancestor(repo, base, target):
            _, conflicts, _ = _replay_target(repo, item, target, attempt, manifest, protect)
            if conflicts:
                _budget.check_frozen(run, snapshot.contract)
                _budget.check_remaining(run, item)
    except BbxError as exc:
        if (exc.phase, exc.code) not in {
            ("lease", "BRANCH_CONTRACT_CHANGED"), ("lease", "API_PIN_DRIFT"),
            ("audit", "UNSAFE_TREE"),
            ("rebase", "GIT_FENCE_DENY"), ("rebase", "PROTECTED_PATH"),
            ("land", "EMPTY_DELTA"), ("land", "GIT_FENCE_DENY"), ("rebase", "REBASE_NON_TEXT_CONFLICT"),
            ("context", "CONTEXT_ROUNDS_EXCEEDED"), ("budget", "BUDGET_ATTEMPTS_EXHAUSTED"),
            ("budget", "BUDGET_DEADLINE_EXCEEDED"), ("budget", "BRANCH_BUDGET_CHANGED"),
        }:
            raise
        return {"target_tip": target, **exc.to_payload()}
    raise BbxError("run", "SLICE_ALREADY_STAGED", sid)


def validate_pending(repo, run, item, *, discard=False):
    pending = item["pending_rebase"]
    sid = item["slice_id"]
    base = slice_base(run, item)
    target = parse_commit_oid(pending["target_tip"], phase="rebase")
    if (pending["old_base_sha"] != base or pending["old_head_sha"] != item["head_sha"]
            or target == base or not g.ancestor(repo, base, target)):
        raise BbxError("rebase", "REBASE_INTERRUPTED", sid)
    if "old_staged_oid" in pending:
        if (pending["archive"] is not None
                or pending["old_staged_oid"] != (item["staged_oid"] or item["pending_stage"])):
            raise BbxError("rebase", "REBASE_INTERRUPTED", sid)
    else:
        # The stable writer journals before removing its staged ref and moving the draft.
        archive = Path(item["wt_real"]).parent / f".recast-{sid}-g{item['generation']}"
        if (not discard or pending["archive"] != str(archive) or archive.is_symlink()
                or pending["session_id"] != item["session_id"] or pending["patch_exported"] is not False):
            raise BbxError("rebase", "REBASE_INTERRUPTED", sid)
    return target


def prepare(repo, run, item, snapshot):
    protect = _landing.publication_protection(run, snapshot)
    base, source = slice_base(run, item), item["head_sha"]
    pending = item["pending_rebase"]
    if pending:
        target = validate_pending(repo, run, item)
        previous = latest(item)
        if previous.get("pinned_oid") and previous["base_sha"] == target:
            # A crash after export can reuse even a mixed conflict resolution without another turn.
            candidate.audit(repo, run, item, previous)
            _stage.check_protection(repo, item["slice_id"], target, previous["pinned_oid"], protect)
            return dict(replay_tree=g.line(repo, "rev-parse", previous["pinned_oid"] + "^{tree}"),
                        prior_deliverables=candidate.owner(item, previous)["turn"]["deliverables"],
                        dynamic_read_pins=list(previous["dynamic_read_pins"]))
    else:
        target = g.ref_oid(repo, run["target_ref"])
        if not target or not g.ancestor(repo, base, target):
            raise BbxError("rebase", "INVALID_REBASE_TARGET", run["target_ref"])
        if target == base:
            raise BbxError("rebase", "REBASE_TARGET_UNCHANGED", target)
        staged = _stage.checked_stage(repo, run, item)
        item["pending_rebase"] = dict(old_base_sha=base, old_head_sha=source, target_tip=target,
                                      old_staged_oid=staged, archive=None)
        item["generation"] += 1
    return _replay(repo, run, item, target, base, source, protect)


def finish(repo, run, item, attempt):
    pending = item["pending_rebase"]
    if not attempt.get("fence_ok") or not attempt.get("pinned_oid"):
        return
    if pending["target_tip"] != attempt["base_sha"] or attempt["pinned_oid"] != attempt["head_sha"]:
        raise BbxError("rebase", "CANDIDATE_MISMATCH", item["slice_id"])
    _stage.retire(repo, run, item, pending["old_staged_oid"])
    item.setdefault("rebases", []).append(pending)
    item.update(base_sha=attempt["base_sha"], head_sha=attempt["head_sha"], pending_rebase=None)
