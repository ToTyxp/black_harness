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


def _source(item, base, source):
    for row in reversed(item["rounds"]):
        if row.get("pinned_oid") == source and row.get("fence_ok") is True and row["base_sha"] == base:
            return row
    raise BbxError("rebase", "CANDIDATE_MISMATCH", item["slice_id"])


def _replay(repo, run, item, target, base, source, protect):
    result = {}
    if source != base:
        original = _source(item, base, source)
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


def _failed_reverify(row, pending, original, previous, item):
    head = pending["old_head_sha"]
    failure = row.get("failure")
    version = row.get("spec_version")
    if (type(version) is not int or not previous["spec_version"] <= version <= item["spec_version"]
            or version == previous["spec_version"] and row["spec"] != previous["spec"]
            or version == item["spec_version"] and row["spec"] != item["spec"]):
        return False
    return (row["dispatch_kind"] == "reverify" and row["state"] == "finished"
            and row.get("ended_at") and "owner_pid" not in row and row.get("lease_id")
            and "dynamic_read_pins" not in row and "runner_authority" not in row and "candidate_delta" not in row
            and row["turn"]["ok"] is True and row["turn"]["worker_state"] == "completed"
            and row.get("ok") is False and row.get("fence_ok") is False and row.get("staged") is False
            and isinstance(failure, dict) and failure.get("phase") == "audit"
            and failure.get("code") == row.get("reason") == "GIT_FENCE_DENY"
            and row["base_sha"] == pending["old_base_sha"] and row["expected_head_sha"] == head
            and row.get("head_sha") == row.get("pinned_oid") == head
            and row.get("candidate_round_id") == original["round_id"])


def _recovery_matches(run, item, pending):
    recovery = item.get("recovery")
    if (not isinstance(recovery, dict) or type(recovery.get("generation")) is not int
            or not 0 < recovery["generation"] < pending["generation"]):
        return False
    # Validate the retired lease against the immutable submit ticket at its original generation.
    first = item["rounds"][0]
    submitted = dict(slice_id=item["slice_id"], lease=recovery,
                     generation=recovery["generation"], spec=first["spec"])
    leases.require_owner(run, submitted, recovery["lease_id"], "ESCALATED")
    return (first["generation"] > recovery["generation"]
            or first["generation"] == recovery["generation"] and first["lease_id"] == recovery["lease_id"]
            and first["budget"]["attempt_id"] == recovery["attempt_id"])


def _matches_recasts(item, pending, generation):
    count = item["generation"] - generation
    head, base = pending["old_head_sha"], pending["old_base_sha"]
    if not count:
        return item["head_sha"] == head
    history = item.get("recasts", ())
    if (not 0 < count <= len(history) or item["head_sha"] != base
            or item.get("recast_after_round_id") != item["rounds"][-1]["round_id"]):
        return False
    for entry in history[-count:]:
        if entry["previous_head_sha"] != head or entry["previous_head_source"] not in ("ledger", "imported_ref"):
            return False
        head = base
    return True


def _retirement_matches(repo, run, item, pending):
    """Account for each generation after the frozen replay, exclusively for withdrawal."""
    rounds = item["rounds"]
    end = len(rounds)
    while end and rounds[end - 1]["dispatch_kind"] == "reverify":
        end -= 1
    if not end or not _stage.matches_rebase_round(pending, rounds[end - 1]):
        raise BbxError("recast", "STAGED_CHAIN_MISMATCH", item["slice_id"])
    generation = pending["generation"]
    base, head = pending["old_base_sha"], pending["old_head_sha"]
    if pending["old_staged_oid"]:
        return generation == item["generation"] and head == item["head_sha"] and end == len(rounds)
    if head == base:
        return end == len(rounds) and _matches_recasts(item, pending, generation)

    original = candidate.exporter(item, _source(item, base, head))
    if (original.get("fence_ok") is not True or original["state"] != "finished"
            or type(original.get("generation")) is not int or not 0 < original["generation"] < generation
            or original.get("head_sha") != head or original.get("full_commits") != [head]):
        return False
    candidate.audit_export_retirement(repo, run, item, original)
    if end < len(rounds) and "request" in run and not _recovery_matches(run, item, pending):
        return False
    previous = rounds[end - 1]
    for number, row in enumerate(rounds[end:], end + 1):
        # Only manual recovery of a submitted ticket increments the stable writer's generation.
        generation += int("request" in run)
        if (row["round_id"] != f"r{number}" or type(row.get("generation")) is not int
                or row["generation"] != generation or row.get("lease_id") == previous.get("lease_id")
                or not _failed_reverify(row, pending, original, previous, item)):
            return False
        previous = row
    return _matches_recasts(item, pending, generation)


def _matches_source(repo, run, item, pending, discard):
    if "old_staged_oid" not in pending:
        return pending["old_head_sha"] == item["head_sha"]
    generation, version = pending.get("generation"), pending.get("spec_version")
    if (type(generation) is not int or type(item["generation"]) is not int or generation < 2
            or type(version) is not int or version < 1
            or pending["old_staged_oid"] != (item["staged_oid"] or item["pending_stage"])):
        return False
    if not _stage.matches_rebase_spec(pending, item) and not (discard and version < item["spec_version"]):
        return False
    if discard:
        return _retirement_matches(repo, run, item, pending)
    return generation == item["generation"] and pending["old_head_sha"] == item["head_sha"]


def _validate_pending(repo, run, item, pending, *, discard=False):
    sid = item["slice_id"]
    base = slice_base(run, item)
    target = parse_commit_oid(pending["target_tip"], phase="rebase")
    if (pending["old_base_sha"] != base or not _matches_source(repo, run, item, pending, discard)
            or target == base or not g.ancestor(repo, base, target)):
        raise BbxError("rebase", "REBASE_INTERRUPTED", sid)
    if "old_staged_oid" not in pending:
        # The stable writer journals before removing its staged ref and moving the draft.
        archive = Path(item["wt_real"]).parent / f".recast-{sid}-g{item['generation']}"
        if (not discard or pending["archive"] != str(archive) or archive.is_symlink()
                or pending["session_id"] != item["session_id"] or pending["patch_exported"] is not False):
            raise BbxError("rebase", "REBASE_INTERRUPTED", sid)
    return target


def recast_source(repo, run, item, pending):
    """Prove journal evolution and both refs before persisting any withdrawal."""
    try:
        if pending:
            _validate_pending(repo, run, item, pending, discard=True)
        return _stage.recast_source(repo, run, item, pending)
    except (KeyError, TypeError) as exc:
        raise BbxError("recast", "STAGED_CHAIN_MISMATCH", item["slice_id"]) from exc


def prepare(repo, run, item, snapshot):
    protect = _landing.publication_protection(run, snapshot)
    base, source = slice_base(run, item), item["head_sha"]
    pending = pending_rebase(item)
    if pending:
        target = _validate_pending(repo, run, item, pending)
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
