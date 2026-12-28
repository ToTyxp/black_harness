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


def _source(item, base, source, generation):
    for row in reversed(item["rounds"]):
        if row.get("pinned_oid") == source and row.get("fence_ok") is True and row["base_sha"] == base:
            original = candidate.exporter(item, row)
            if (not candidate.is_export(original) or not _stage.spec_follows(original, row)
                    or not _stage.spec_follows(row, item)):
                break
            # Manual ticket recovery can reverify a worker export in a later generation.
            if all(r.get("fence_ok") is True and r["state"] == "finished"
                   and type(r.get("generation")) is int and 0 < r["generation"] <= generation
                   and ("recovery" in item or r["generation"] == generation)
                   and r.get("head_sha") == source and r.get("full_commits") == [source]
                   for r in (original, row)):
                return row, original
            break
    raise BbxError("rebase", "CANDIDATE_MISMATCH", item["slice_id"])


def _replay(repo, run, item, target, base, source, protect):
    result = {}
    if source != base:
        pending = pending_rebase(item)
        attempt, original = _source(item, base, source, pending["generation"] - 1 if pending else item["generation"])
        candidate.audit(repo, run, item, attempt)
        candidate.check_inline_export(repo, original)
        manifest = original["turn"]["deliverables"]
        tree, conflicts, deliverables = _replay_target(repo, item, target, attempt, manifest, protect)
        paths = {row["path"] for row in conflicts}
        # Context packing pins only the resolved paths anew against the target.
        result["dynamic_read_pins"] = []
        candidate.inherit_pins(result, attempt, resolved=paths)
        result["prior_deliverables"] = deliverables
        if conflicts:
            result.update(rebase_conflicts=conflicts, conflict_tree=tree)
        else:
            result.update(replay_tree=tree)
    return result


def _require_advance(base, target):
    if target == base:
        raise BbxError("rebase", "REBASE_TARGET_UNCHANGED", target)


def _rebase_end(item, pending):
    """The frozen generation starts with a contiguous sequence of replay attempts."""
    rounds = item["rounds"]
    start = next((i for i, row in enumerate(rounds) if row["generation"] >= pending["generation"]), len(rounds))
    end = start
    while end < len(rounds) and _stage.matches_rebase_round(pending, rounds[end]):
        row = rounds[end]
        if ("dynamic_read_pins" not in row or row["round_id"] != f"r{end + 1}"
                or type(row["generation"]) is not int or type(row["spec_version"]) is not int):
            break
        end += 1
    if end == start:
        raise BbxError("recast", "STAGED_CHAIN_MISMATCH", item["slice_id"])
    return end


def _rejected_worker(row, used):
    """Stable dispatch records runner authority before it can authorize a worker."""
    turn = row["turn"]
    return (row["dispatch_kind"] == "worker" and "pinned_oid" not in row and "candidate_round_id" not in row
            and row["fence_ok"] is None and row["attempt_state"] == "rejected" and row["attempt_states"] == {}
            and row["attempt_no"] == used + 1 and turn["ok"] is False and turn["worker_state"] is None
            and turn["reason"] == row["reason"] and not turn["metrics"].get("turn_started")
            and all(turn["metrics"][key] == [] for key in (
                "authorized_attempt_ids", "started_attempt_ids", "unknown_attempt_ids")))


def _rejected_reverify(row, base, head, source_id):
    failure, turn = row["failure"], row["turn"]
    return (head != base and row["pinned_oid"] == head and row["candidate_round_id"] == source_id
            and row["fence_ok"] is False and failure["phase"] == "audit" and failure["code"] == row["reason"]
            and not row.keys() & {"runner_authority", "attempt_states", "attempt_state", "budget"}
            and row["lease_id"] and turn["ok"] is True and turn["worker_state"] == "completed"
            and turn["metrics"] == {})


def _rejected_round(row, base, head, source_id, used):
    turn = row["turn"]
    if (row["state"] != "finished" or not row["ended_at"] or "owner_pid" in row
            or row["ok"] is not False or row["staged"] is not False or not row["reason"]
            or row["base_sha"] != base or row["expected_head_sha"] != head or row["head_sha"] != head
            or row["delta_commits"] != [] or row.keys() & {
                "dynamic_read_pins", "context_attempt_states", "context_rounds", "candidate_delta",
                "full_commits", "verify", "local_verify", "join_verify"}
            or not isinstance(turn["metrics"], dict) or leases.result_unknown(turn)
            or turn["deliverables"] != [] or turn["started_attempt_ids"] != []
            or turn["pool_instance_id"] is not None or turn["turn_id"] is not None):
        return False
    if row["dispatch_kind"] == "reverify":
        return _rejected_reverify(row, base, head, source_id)
    return _rejected_worker(row, used)


def _recovery_matches(run, item, pending):
    recovery = item.get("recovery")
    if (not isinstance(recovery, dict) or type(recovery.get("generation")) is not int
            or not 0 < recovery["generation"] < pending["generation"]):
        return False
    first = item["rounds"][0]
    generation = recovery["generation"]
    if type(first["generation"]) is not int or first["generation"] < generation:
        return False
    if first["generation"] == generation:
        if first["lease_id"] != recovery["lease_id"] or first["budget"]["attempt_id"] != recovery["attempt_id"]:
            return False
        spec = first["spec"]
    else:
        # A host failure leaves no submitted round. Manual dispatch can freeze a different scope.
        scope = recovery["write_scope"]
        if not leases.unstarted_recovery(item) or not leases.check_scope(scope, []):
            return False
        spec = {"scope": {"allowed": scope}}
    submitted = dict(slice_id=item["slice_id"], lease=recovery, generation=generation, spec=spec)
    leases.require_owner(run, submitted, recovery["lease_id"], "ESCALATED")
    return True


def _matches_recasts(item, pending, count, last_reset):
    history = item.get("recasts", ())
    if not count:
        return item["head_sha"] == pending["old_head_sha"]
    if count > len(history) or item["recast_after_round_id"] != last_reset:
        return False
    head, base = pending["old_head_sha"], pending["old_base_sha"]
    for entry in history[-count:]:
        if entry["previous_head_sha"] != head or entry["previous_head_source"] not in ("ledger", "imported_ref"):
            return False
        head = base
    return item["head_sha"] == head


def _matches_history(run, item, pending, end, source_id):
    rounds = item["rounds"]
    base, head = pending["old_base_sha"], pending["old_head_sha"]
    # Only manual ticket recovery advances once per dispatch. Other gaps require recast receipts.
    step = int("request" in run)
    if step and end < len(rounds) and not _recovery_matches(run, item, pending):
        return False
    previous = rounds[end - 1]
    seen = {row.get("lease_id") for row in rounds[:end]}
    count, last_reset = 0, None
    for number, row in enumerate(rounds[end:], end + 1):
        if (row["round_id"] != f"r{number}" or type(row["generation"]) is not int
                or not _stage.spec_follows(previous, row) or "lease_id" in row and row["lease_id"] in seen):
            return False
        gap = row["generation"] - previous["generation"] - step
        if gap < 0:
            return False
        if gap:
            head = base
            count += gap
            last_reset = previous["round_id"]
        if not _rejected_round(row, base, head, source_id, item["attempts_used"]):
            return False
        seen.add(row.get("lease_id"))
        previous = row
    remaining = item["generation"] - previous["generation"]
    return (remaining >= 0 and _stage.spec_follows(previous, item)
            and _matches_recasts(item, pending, count + remaining, previous["round_id"] if remaining else last_reset))


def _retirement_matches(repo, run, item, pending):
    """Account for each generation after the frozen replay, exclusively for withdrawal."""
    end = _rebase_end(item, pending)
    generation = pending["generation"]
    base, head = pending["old_base_sha"], pending["old_head_sha"]
    if pending["old_staged_oid"]:
        return generation == item["generation"] and head == item["head_sha"] and end == len(item["rounds"])
    source_id = None
    if head != base:
        _, original = _source(item, base, head, generation - 1)
        candidate.audit_export_retirement(repo, run, item, original)
        source_id = original["round_id"]
    return _matches_history(run, item, pending, end, source_id)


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


def _audit_displaced_head(repo, run, item):
    base, head = slice_base(run, item), item["head_sha"]
    if head != base:
        _, original = _source(item, base, head, item["generation"])
        candidate.audit_export_retirement(repo, run, item, original)


def settle_import(repo, state, run, item, *, recovering=None):
    """Record ownership before restoring HEAD, so either side of the ref CAS is recoverable."""
    if pending_rebase(item):
        return
    # Physical drafts have their own retirement record and cannot prove a pure Git export.
    if "retired_workspace" in item and not any("dynamic_read_pins" in row for row in item["rounds"]):
        return
    imported = _stage.interrupted_import(repo, run, item)
    if not imported or recovering and imported == recovering.get("pinned_oid"):
        return
    _audit_displaced_head(repo, run, item)
    retired = item.setdefault("retired_imports", [])
    if imported not in retired:
        retired.append(imported)
        leases.save_run(state, run)
    if item["head_sha"] != slice_base(run, item):
        ref = g.imported_ref(run["run_id"], item["slice_id"])
        g.git(repo, "update-ref", "--no-deref", ref, item["head_sha"], imported)


def recast_source(repo, run, item, pending):
    """Prove journal evolution and both refs before persisting any withdrawal."""
    try:
        if pending:
            _validate_pending(repo, run, item, pending, discard=True)
        staged, imported = _stage.recast_source(repo, run, item, pending)
        if not pending and imported:
            _audit_displaced_head(repo, run, item)
        return staged, imported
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
        return _replay(repo, run, item, target, base, source, protect)
    target = g.ref_oid(repo, run["target_ref"])
    if not target or not g.ancestor(repo, base, target):
        raise BbxError("rebase", "INVALID_REBASE_TARGET", run["target_ref"])
    _require_advance(base, target)
    staged = _stage.rebase_source(repo, run, item)
    replay = _replay(repo, run, item, target, base, source, protect)
    item["generation"] += 1
    item["pending_f3_rebase"] = dict(old_base_sha=base, old_head_sha=source, target_tip=target,
                                     old_staged_oid=staged, generation=item["generation"],
                                     spec_version=item["spec_version"], spec_sha256=leases.digest(item["spec"]))
    return replay


def finish(repo, run, item, attempt):
    pending = pending_rebase(item)
    if not attempt.get("fence_ok") or not attempt.get("pinned_oid"):
        return
    if pending["target_tip"] != attempt["base_sha"] or attempt["pinned_oid"] != attempt["head_sha"]:
        raise BbxError("rebase", "CANDIDATE_MISMATCH", item["slice_id"])
    _stage.retire(repo, run, item, pending["old_staged_oid"])
    item.setdefault("rebases", []).append(pending)
    item.update(base_sha=attempt["base_sha"], head_sha=attempt["head_sha"], pending_f3_rebase=None)
