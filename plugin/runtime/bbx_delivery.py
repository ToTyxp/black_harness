"""Batch landing, verified main advancement, and delivery records."""

from __future__ import annotations

from contextlib import suppress
import os
from pathlib import Path
import subprocess
import time

import bbx_git as git
import bbx_ledger as ledger
from bbx_errors import CommandError
from bbx_hook_events import project_merge_telemetry
from bbx_hygiene_cursor import check_simplification_due
from bbx_rounds import _event, _read_run, _slice
from bbx_schema import MAIN_REF, SchemaError, _atomic_write_json, _git_ref_oid, acquire_shared_locks, require_direct_branch
from guards.git_fence import _is_ancestor as _git_is_ancestor

_LAND_RETRY_DELAYS = (0.05, 0.1, 0.2)


def _branch_tip(repo, target_ref):
    return subprocess.check_output(
        ["git", "-C", str(repo), "rev-parse", "--verify", "--end-of-options", target_ref],
        stderr=subprocess.PIPE, text=True,
    ).strip()


def _is_ancestor(repo, ancestor, tip):
    # A historical landed commit can be pruned after its branch is removed.
    return _git_is_ancestor(str(repo), ancestor, tip)


def _landing_slices(run):
    missing = [sid for sid in run["planned_slices"] if not run["slices"].get(sid, {}).get("staged_oid")]
    if missing:
        raise CommandError("land", "SLICES_NOT_STAGED", missing=missing)
    entries = []
    for slice_id in run["planned_slices"]:
        state = run["slices"][slice_id]
        staged_round = next((entry for entry in state["rounds"] if entry["round_id"] == state["staged_round_id"]), None)
        if not staged_round or staged_round.get("pinned_oid") != state["staged_oid"]:
            raise CommandError("land", "STAGED_ROUND_MISMATCH", slice_id)
        entries.append({"slice_id": slice_id, "staged_oid": state["staged_oid"],
                        "commits": staged_round["full_commits"], "touched_paths": state["touched_paths"]})
    return entries


def _cleanup_landed(repo, run):
    warnings = []
    for slice_id in run["planned_slices"]:
        state = _slice(run, slice_id)
        try:
            with ledger.slice_lock(repo, run["run_id"], slice_id, blocking=False):
                git.cleanup_clone(repo, Path(state["wt_real"]), state["staged_oid"])
        except Exception as exc:
            warnings.append({"slice_id": slice_id, "detail": str(exc)})
    return warnings


def _retryable_landing_error(exc):
    if isinstance(exc, SchemaError):
        return exc.code == "BRANCH_CAS_FAILED"
    stderr = os.fsdecode(exc.stderr or b"").lower()
    return "cannot lock ref" in stderr or "unable to create" in stderr and ".lock" in stderr


def _land(args):
    repo, run_id = args.repo, args.run_id
    with ledger.run_lock(repo, run_id):
        run = _read_run(repo, run_id)
        target = run["target_ref"]
        instance_id = run.get("instance_id")
        if run["abandoned"]:
            raise CommandError("land", "RUN_CLOSED")
        landed = run["landed"]
        if landed is None:
            slices = _landing_slices(run)
            prepared = run["pending_landing"]
            retries = iter(_LAND_RETRY_DELAYS)
            while True:
                if prepared is not None:
                    actual = _branch_tip(repo, target)
                    old, new = prepared["current_tip"], prepared["landed_oid"]
                    if actual != old:
                        if actual == new or _is_ancestor(repo, new, actual):
                            break
                        prepared = None
                if prepared is None:
                    replay = git.prepare_and_replay_batch(repo, run_id=run_id, target_ref=target,
                                                          base_sha=run["base_sha"], slices=slices,
                                                          expected_instance_id=instance_id)
                    prepared = {**replay, "target_ref": target}
                    _event(repo, run_id, "batch_landing_prepared", **prepared)
                old, new = prepared["current_tip"], prepared["landed_oid"]
                try:
                    git.advance_target_branch(repo, target, old, new, expected_instance_id=instance_id)
                except (SchemaError, subprocess.CalledProcessError) as exc:
                    if not (_retryable_landing_error(exc) or (
                        isinstance(exc, subprocess.CalledProcessError) and _branch_tip(repo, target) != old
                    )):
                        raise
                    if (delay := next(retries, None)) is None:
                        actual = _branch_tip(repo, target)
                        if actual == new or _is_ancestor(repo, new, actual):
                            break
                        raise
                    time.sleep(delay)
                else:
                    break
            landed = {key: prepared[key] for key in ("target_ref", "current_tip", "landed_oid", "commit_map", "slice_heads")}
            _event(repo, run_id, "batch_landed", **landed)
        else:
            landed = {
                key: landed[key]
                for key in ("target_ref", "current_tip", "landed_oid", "commit_map", "slice_heads")
                if key in landed
            }
    result = {**landed, "run_id": run_id}
    if args.cleanup:
        if warnings := _cleanup_landed(repo, run):
            result["warnings"] = warnings
    return result


def _merge_run_trailers(repo, main_before, verified_sha):
    trailers = git._git_text(repo, "log", "--format=%(trailers:key=BBX-Run,valueonly,unfold)",
                            f"{main_before}..{verified_sha}", "--")
    return set(trailers.splitlines())


def _merge_contains(repo, oid, tip):
    return oid == tip or _is_ancestor(repo, oid, tip)


def _merge_run_ids(record):
    return record.get("runs", record.get("run_ids", ()))


def _merge_runs(repo, snapshot, seed, earlier):
    target, instance_id = snapshot["target_ref"], snapshot["instance_id"]
    verified = snapshot["verified_sha"]
    trailers = _merge_run_trailers(repo, snapshot["main_before"], verified)
    history = [record for record in earlier
               if (record.get("target_ref"), record.get("instance_id")) == (target, instance_id)]
    previous_entries = {
        entry["run_id"]: entry
        for entry in ledger._merge_run_entries(entry for record in history for entry in record.get("run_entries", ()))
    }
    previously_merged = {run_id for run_id, entry in previous_entries.items() if entry["has_merged_evidence"]}
    for record in history:
        represented = {entry["run_id"] for entry in record.get("run_entries", ())}
        previously_merged.update(set(_merge_run_ids(record)) - represented)
    entries = list(seed.get("run_entries", ()))
    seeded = ledger._ordered_merge_runs(entries, _merge_run_ids(seed))
    seeded_ids = set(seeded)
    legacy_seed = seeded_ids - {entry["run_id"] for entry in entries}
    for run_id in ledger.list_run_ids(repo):
        if run_id in previously_merged and run_id not in seeded_ids:
            continue
        # Read the projection and its cursor together, so a concurrent append
        # cannot be counted as observed before its event is visible here.
        with ledger.run_lock(repo, run_id):
            run = ledger.load_run_state(repo, run_id)
            if (run["target_ref"], run["instance_id"]) != (target, instance_id):
                continue
            landed_oid = (run["landed"] or {}).get("landed_oid")
            evidence = run_id in trailers or run_id in legacy_seed or bool(
                landed_oid and _merge_contains(repo, landed_oid, verified)
            )
            if not evidence and instance_id is None and run_id not in seeded_ids:
                continue
            offset = ledger.run_log_complete_offset(repo, run_id)
        previous = previous_entries.get(run_id)
        if not evidence and run_id not in seeded_ids and previous and offset <= previous["ledger_offset"]:
            continue
        entries.append({"run_id": run_id, "created_at": run["ts"], "ledger_offset": offset,
                        "has_merged_evidence": evidence})
    entries = ledger._merge_run_entries(entries)
    return ledger._ordered_merge_runs(entries, seeded), entries


def _merge_reviews(repo, snapshot, seed, earlier):
    instance_id = snapshot["instance_id"]
    recorded = {review_id for record in earlier for review_id in record.get("reviews", ())}
    timestamps = {}
    for review in ledger.read_review_records(repo, target_ref=snapshot["target_ref"], instance_id=instance_id):
        review_id = review.get("review_id")
        # The ledger uses None as an unfiltered instance query.
        if isinstance(review_id, str) and review.get("instance_id") == instance_id:
            timestamps[review_id] = review.get("ts")
    reviews = (set(timestamps) - recorded) | set(seed.get("reviews", ()))
    return sorted(reviews, key=lambda review_id: ledger._run_entry_order({
        "run_id": review_id, "created_at": timestamps.get(review_id),
    }))


def _merge_snapshot(repo, metadata, main_before, seed, earlier_records):
    snapshot = {**metadata, "main_before": main_before}
    earlier = [record for record in earlier_records if _merge_contains(repo, record["main_after"], main_before)]
    snapshot["runs"], snapshot["run_entries"] = _merge_runs(repo, snapshot, seed, earlier)
    snapshot["reviews"] = _merge_reviews(repo, snapshot, seed, earlier)
    return snapshot


def _publish_merge(repo, snapshot):
    return ledger.write_merge_record(repo, run_ids=snapshot["runs"], canonical_order=True,
                                     **{key: value for key, value in snapshot.items() if key != "runs"})


def _merge_main(args):
    repo = git._primary(args.repo)
    target = git.branch_ref(repo, args.branch)
    child_path = git._child_path(repo, target)
    verified = git._oid(args.verified_sha)
    directory = ledger.merges_dir(repo)
    ledger._metadata_directory(directory, create=True)
    with ledger._file_lock(directory / ".merge-main.lock"):
        result, instance_id = _merge_verified(repo, args.branch, target, verified, directory / f".{verified}.pending")
        if args.cleanup:
            _cleanup_merged_child(repo, target, verified, child_path, expected_instance_id=instance_id)
    # Cursor I/O runs outside .merge-main.lock and never blocks on a busy hygiene lock.
    with suppress(Exception):
        simplification = check_simplification_due(
            repo, seed_sha=result["main_before"], head_sha=result["main_after"], blocking=False,
        )
        if simplification["due"]:
            result["simplification_due"] = simplification
    return result


def _check_merge_boundary(repo, target, verified, current, *, included, recovering):
    if not included and not _is_ancestor(repo, current, verified):
        raise CommandError("merge", "NON_FAST_FORWARD", f"{current} is not an ancestor of {verified}")
    if not recovering:
        require_direct_branch(str(repo), target)
        child_tip = _git_ref_oid(str(repo), target)
        if child_tip != verified and (child_tip or not included):
            raise CommandError("merge", "CHILD_SHA_MISMATCH", f"{target} no longer points to {verified}")


def _merge_verified(repo, branch, target, verified, pending_path):
    require_direct_branch(str(repo), MAIN_REF)
    current = _branch_tip(repo, MAIN_REF)
    records = ledger.read_merge_records(repo)
    prior = next((record for record in records if record.get("verified_sha") == verified), {})
    ledger._require_regular_or_missing(pending_path)
    pending = ledger._read_json_record(pending_path) or {}
    for record in (prior, pending):
        if record and (record.get("target_ref"), record.get("main_after")) != (target, verified):
            raise CommandError("merge", "MERGE_RECORD_CONFLICT", verified)
    intent = {**pending, **prior}
    # An existing legacy snapshot cannot identify a branch that has since been recreated.
    instance_id = intent.get("instance_id") if intent else ledger.read_branch_instance(repo, target)
    if "intent_source" in intent:
        intent_source = intent["intent_source"]
    else:
        source = ledger.read_intent_source(repo, target, expected_instance_id=instance_id)
        intent_source = source if instance_id is not None else None
    metadata = {
        "verified_sha": verified, "target_ref": target, "instance_id": instance_id,
        "main_after": verified, "merged_at": intent.get("merged_at") or ledger._utc_now(), "intent_source": intent_source,
    }
    earlier = [record for record in records if record is not prior]
    for attempt in range(2):
        included = _merge_contains(repo, verified, current)
        _check_merge_boundary(repo, target, verified, current, included=included, recovering=bool(intent and included))
        if prior and not included and current != prior["main_before"]:
            raise CommandError("merge", "MAIN_MOVED", f"Main no longer contains {verified}")
        before = intent.get("main_before", current) if included else current
        seed = intent if before == intent.get("main_before") else {}
        merged = _merge_snapshot(repo, metadata, before, seed, earlier)
        if not included or not intent:
            _atomic_write_json(str(pending_path), merged)
        if included:
            break
        try:
            advanced = git.merge_child_to_main(repo, branch, verified, cleanup=False,
                                               expected_main_before=before, expected_instance_id=instance_id)
        except (Exception, KeyboardInterrupt) as exc:
            actual = None
            with suppress(OSError, subprocess.SubprocessError):
                actual = _branch_tip(repo, MAIN_REF)
            if actual is not None and _merge_contains(repo, verified, actual):
                if isinstance(exc, (SchemaError, subprocess.CalledProcessError)):
                    merged = _merge_snapshot(repo, metadata, before, merged, earlier)
                    break
                raise
            if actual is not None:
                pending_path.unlink(missing_ok=True)
            if not isinstance(exc, (SchemaError, subprocess.CalledProcessError)):
                raise
            if isinstance(exc, SchemaError) and exc.code not in ("MAIN_MOVED", "BRANCH_CAS_FAILED"):
                raise
            if actual is None:
                raise
            if attempt:
                _check_merge_boundary(repo, target, verified, actual, included=False, recovering=False)
                if isinstance(exc, SchemaError):
                    raise CommandError("merge", exc.code, exc.message) from exc
                raise
            if isinstance(exc, subprocess.CalledProcessError) and actual == current and not _retryable_landing_error(exc):
                raise
            current = actual
        else:
            if not _merge_contains(repo, verified, _branch_tip(repo, MAIN_REF)):
                raise CommandError("merge", "MAIN_MOVED", f"Main no longer contains {verified}")
            if advanced["main_before"] != before:
                merged = _merge_snapshot(repo, metadata, before, merged, earlier)
            break
    record = _publish_merge(repo, merged)
    pending_path.unlink(missing_ok=True)
    runs_landed = sum(entry["has_merged_evidence"] for entry in merged["run_entries"])
    telemetry = {"intent_source_kind": (intent_source or {}).get("kind"), "instance_bound": instance_id is not None,
                 "runs_landed": runs_landed, "runs_unlanded": len(merged["run_entries"]) - runs_landed,
                 "reviews_bound": len(merged["reviews"]), "pending_reentry": bool(pending)}
    previous_ids = set(_merge_run_ids(prior))
    result = {
        **{key: merged[key] for key in ("target_ref", "main_before", "main_after")},
        "run_ids": [run_id for run_id in merged["runs"] if run_id not in previous_ids], "merge_record": str(record),
        "merge_telemetry": {"intent_source_kind": "none", **project_merge_telemetry(telemetry)},
    }
    return result, instance_id


def _cleanup_merged_child(repo, target, verified, child_path, *, expected_instance_id):
    with acquire_shared_locks(str(repo)):
        require_direct_branch(str(repo), MAIN_REF)
        if not _is_ancestor(repo, verified, _branch_tip(repo, MAIN_REF)):
            raise CommandError("merge", "MAIN_MOVED", f"Main no longer contains {verified}")
        require_direct_branch(str(repo), target)
        if _git_ref_oid(str(repo), target) != verified:
            return
        instance_id = ledger.verify_branch_instance(repo, target, expected_instance_id)
        if instance_id != expected_instance_id:
            return
        child = git._managed_child(repo, target, child_path)
        if child:
            if git._git_bytes(child, "--no-optional-locks", "status", "--porcelain", "--untracked-files=all"):
                raise CommandError("merge", "DIRTY_CHILD_WORKTREE", f"Cannot clean up edited child checkout: {child}")
            git._git(repo, "worktree", "remove", "--", str(child))
        git._git(repo, "update-ref", "--no-deref", "-d", target, verified)
        if instance_id is not None:
            ledger.remove_branch_instance(repo, target, expected_instance_id=instance_id)
