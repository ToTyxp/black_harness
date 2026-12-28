"""Journal target replay until its replacement commit has been persisted and audited."""

from vocab import BbxError

from . import _candidate_tree as candidate, _git as g, _landing, _stage
from ._spec import latest, slice_base


def _replay(repo, run, item, target, base, source):
    sid = item["slice_id"]
    result = {}
    if source != base:
        original = next((a for a in reversed(item["rounds"]) if a.get("pinned_oid") == source
                         and a.get("fence_ok") and a["base_sha"] == base), None)
        if not original:
            raise BbxError("rebase", "CANDIDATE_MISMATCH", sid)
        candidate.audit(repo, run, item, original)
        manifest = candidate.owner(item, original)["turn"]["deliverables"]
        tree, conflicts = _landing._replay(repo, target, base, source, item["spec"]["scope"],
                                            rebase_manifest=manifest)
        paths = {row["path"] for row in conflicts}
        # Context packing pins only the resolved paths anew against the target.
        result["dynamic_read_pins"] = [pin for pin in original["dynamic_read_pins"] if pin["path"] not in paths]
        result["prior_deliverables"] = candidate.replay_manifest(
            repo, target, tree, manifest, paths, item["spec"]["scope"])
        if conflicts:
            result.update(rebase_conflicts=conflicts, conflict_tree=tree)
        else:
            result.update(replay_tree=tree)
    return result


def prepare(repo, run, item):
    base, source = slice_base(run, item), item["head_sha"]
    pending = item["pending_rebase"]
    if pending:
        if ("old_staged_oid" not in pending or pending["old_base_sha"] != base
                or pending["old_head_sha"] != source):
            raise BbxError("rebase", "REBASE_INTERRUPTED", item["slice_id"])
        target = pending["target_tip"]
        previous = latest(item)
        if previous.get("pinned_oid") and previous["base_sha"] == target:
            # A crash after export can reuse even a mixed conflict resolution without another turn.
            candidate.audit(repo, run, item, previous)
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
    return _replay(repo, run, item, target, base, source)


def finish(repo, run, item, attempt):
    pending = item["pending_rebase"]
    if not attempt.get("fence_ok") or not attempt.get("pinned_oid"):
        return
    if pending["target_tip"] != attempt["base_sha"] or attempt["pinned_oid"] != attempt["head_sha"]:
        raise BbxError("rebase", "CANDIDATE_MISMATCH", item["slice_id"])
    _stage.retire(repo, run, item, pending["old_staged_oid"])
    item.setdefault("rebases", []).append(pending)
    item.update(base_sha=attempt["base_sha"], head_sha=attempt["head_sha"], pending_rebase=None)
