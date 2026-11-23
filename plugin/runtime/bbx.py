#!/usr/bin/env python3
"""BBX V9.0 unified control-plane CLI (single-line JSON stdout, exit 0/1).

Subcommands:
  child-create <repo> <branch>
  batch-init   <repo> --branch <feat/*> --goal <str> [--run-id <id>] (--slices <json_or_-> | --slices-file <path>)
  run          <repo> <run_id> <slice_id> [--backend codex] [--tier sol|astra] [--auto-stage]
               [--continue] [--note <str>] [--findings <json_or_->] [--expect-round <rN>]
  update-spec  <repo> <run_id> <slice_id> --patch <json_or_->
  stage        <repo> <run_id> <slice_id> [--cleanup]
  recast       <repo> <run_id> <slice_id> [--reason <str>]
  land-batch   <repo> <run_id> [--cleanup]
  merge-main   <repo> <branch> <verified_sha> [--cleanup]
  review       <repo> --prompt <file> [--out <file>] [--mode reviewer|plan-audit]
               [--effort low|medium|high|xhigh|max] [--session <sid>] [--backend codex]
  probe        [--backend codex] [--stats]
  status       <repo> [run_id]
  gc           <repo> [--apply]
"""

from __future__ import annotations

from argparse import ArgumentParser
from contextlib import redirect_stdout
from dataclasses import asdict
from io import StringIO
import json
from pathlib import Path
import signal
import subprocess
import sys
from uuid import uuid4

_RUNTIME_DIR = Path(__file__).resolve().parent
_PLUGIN_ROOT = _RUNTIME_DIR.parent
for _entry in (str(_PLUGIN_ROOT), str(_RUNTIME_DIR), str(_PLUGIN_ROOT / "scripts")):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

import bbx_git as git
import bbx_ledger as ledger
from bbx_adapters import DEFAULT_BACKEND, TurnRequest, TurnResult, format_board, probe_backend, run_review, run_turn
from bbx_pool_bridge import receipt_git_stat
from bbx_pool_home import write_private
from bbx_schema import MODULE_ID_RE

_WORKER_RULES = Path(__file__).resolve().parent / "prompts" / "WORKER_AGENTS.md"


class CommandError(Exception):
    def __init__(self, phase, reason, detail="", **fields):
        super().__init__(detail)
        self.result = _failure(phase, reason, detail, **fields)


class JsonParser(ArgumentParser):
    def error(self, message):
        raise CommandError("arguments", "INVALID_ARGUMENTS", message)


def _failure(phase, reason, detail="", **fields):
    return {"ok": False, "phase": phase, "reason": reason, "detail": detail, **fields}


def _json_arg(raw):
    return json.load(sys.stdin) if raw == "-" else json.loads(raw)


def _event(repo, run_id, kind, **fields):
    # Mutations that compare projected state and append rely on the ledger's
    # run lock being reentrant when append_event takes the same lock.
    return ledger.append_event(repo, run_id, {"type": kind, "run_id": run_id, **fields})


def _read_run(repo, run_id):
    events = ledger.read_events(repo, run_id)
    if not events:
        raise CommandError("ledger", "RUN_NOT_FOUND", run_id)
    return ledger.project_run(events)


def _slice(run, slice_id):
    try:
        return run["slices"][slice_id]
    except KeyError as exc:
        raise CommandError("ledger", "SLICE_NOT_FOUND", slice_id) from exc


def _require_open(run, phase):
    if run["abandoned"] or run["landed"] or run["pending_landing"]:
        raise CommandError(phase, "RUN_CLOSED")


def _require_unstaged(run, state, phase):
    _require_open(run, phase)
    if state["staged_oid"]:
        raise CommandError(phase, "SLICE_ALREADY_STAGED")


def _branch_tip(repo, target_ref):
    return subprocess.check_output(
        ["git", "-C", str(repo), "rev-parse", "--verify", "--end-of-options", target_ref],
        stderr=subprocess.PIPE, text=True,
    ).strip()


def _is_ancestor(repo, ancestor, tip):
    result = subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", ancestor, tip],
                            capture_output=True, text=True)
    # A historical landed commit can be pruned after its branch is removed.
    if result.returncode not in (0, 1, 128):
        result.check_returncode()
    return result.returncode == 0


def _manifest(items):
    if not isinstance(items, list) or not items:
        raise CommandError("batch-init", "INVALID_SLICES", "Expected a nonempty JSON array")
    manifest = []
    seen = set()
    for item in items:
        if isinstance(item, str):
            item = {"slice_id": item}
        if not isinstance(item, dict):
            raise CommandError("batch-init", "INVALID_SLICE", "Expected a slice ID or an object")
        slice_id = item.get("slice_id")
        backend = item.get("backend", DEFAULT_BACKEND)
        if (not isinstance(slice_id, str) or not MODULE_ID_RE.fullmatch(slice_id)
                or slice_id.startswith(".") or slice_id.endswith(".lock") or ".." in slice_id
                or not isinstance(backend, str) or not backend.strip()):
            raise CommandError("batch-init", "INVALID_SLICE", "Invalid slice ID or backend")
        if slice_id in seen:
            raise CommandError("batch-init", "DUPLICATE_SLICE", slice_id)
        fields = {key: value for key, value in item.items() if key not in ("slice_id", "backend")}
        if "spec" in fields:
            if len(fields) != 1:
                raise CommandError("batch-init", "AMBIGUOUS_SPEC", slice_id)
            fields = fields["spec"]
        spec, _ = ledger.validate_slice_spec(fields)
        seen.add(slice_id)
        manifest.append({"slice_id": slice_id, "backend": backend, "spec": spec})
    return manifest


def _child_create(args):
    return git.child_create(args.repo, args.branch)


def _batch_init(args):
    repo = args.repo
    if args.slices_file is not None:
        with Path(args.slices_file).expanduser().open(encoding="utf-8") as stream:
            items = json.load(stream)
    else:
        items = _json_arg(args.slices)
    manifest = _manifest(items)
    run_id = args.run_id or uuid4().hex
    target_ref = git.branch_ref(repo, args.branch)

    with ledger.run_lock(repo, run_id):
        events = ledger.read_events(repo, run_id)
        if events:
            first = events[0]
            if (first.get("slice_manifest") != manifest or first.get("goal") != args.goal
                    or first.get("target_ref") != target_ref):
                raise CommandError("batch-init", "RUN_MANIFEST_CONFLICT", run_id)
            run = ledger.project_run(events)
            base_sha = run["base_sha"]
            if all(item["slice_id"] in run["slices"] for item in manifest):
                return {"run_id": run_id, "run": run}
            _require_open(run, "batch-init")
        else:
            child = git.child_create(repo, args.branch)
            base_sha = child["base_sha"]
            _event(repo, run_id, "run_created", target_ref=target_ref, base_sha=base_sha,
                   goal=args.goal, planned_slices=[item["slice_id"] for item in manifest], slice_manifest=manifest)

    for item in manifest:
        slice_id = item["slice_id"]
        with ledger.slice_lock(repo, run_id, slice_id, blocking=True):
            if slice_id in ledger.load_run_state(repo, run_id)["slices"]:
                continue
            wt = git.create_slice_clone(repo, run_id=run_id, slice_id=slice_id, base_sha=base_sha,
                                        target_ref=target_ref, scope=item["spec"].get("scope"))
            _event(repo, run_id, "slice_created", **item, wt_real=str(wt), head_sha=base_sha, spec_version=1)
    return {"run_id": run_id, "run": ledger.load_run_state(repo, run_id)}


def _update_spec(args):
    repo, run_id, slice_id = args.repo, args.run_id, args.slice_id
    patch = _json_arg(args.patch)
    if not isinstance(patch, dict):
        raise CommandError("spec", "INVALID_SPEC_PATCH", "Expected a JSON object")
    with ledger.run_lock(repo, run_id):
        run = _read_run(repo, run_id)
        state = _slice(run, slice_id)
        _require_unstaged(run, state, "spec")
        spec, missing = ledger.validate_slice_spec({**state["spec"], **patch})
        version = state["spec_version"]
        if spec != state["spec"]:
            version += 1
            _event(repo, run_id, "spec_updated", slice_id=slice_id, spec_version=version, spec=spec)
    return {"run_id": run_id, "slice_id": slice_id, "spec_version": version, "spec": spec, "missing": missing}


def _round_params(run, state, started):
    return {"run_id": run["run_id"], "slice_id": state["slice_id"], "round_id": started["round_id"],
            "base_sha": run["base_sha"], "expected_head_sha": started["expected_head_sha"],
            "scope": started["spec"]["scope"]}


def _latest_round(state):
    return state["rounds"][-1] if state["rounds"] else {}


def _prompt(run, started, *, findings, note):
    task = {
        "run_id": run["run_id"], "slice_id": started["slice_id"], "round_id": started["round_id"],
        "goal": run["goal"], "base_sha": run["base_sha"], "expected_head_sha": started["expected_head_sha"],
        "spec_version": started["spec_version"], **started["spec"], "findings": findings, "note": note,
    }
    return (
        "Follow the worker rules below for this round. Use the round's slice_id in commit trailers.\n"
        "Use context_refs as repository-relative references. Commit progress with ./.task-tmp/bbx-step-git.\n"
        "Return only the V9 worker receipt with state (completed, blocked, or failed), summary, and assumptions.\n"
        "The host records real commits and runs verification against the imported commit.\n\n"
        + json.dumps(task, ensure_ascii=False, indent=2) + "\n\n"
        + _WORKER_RULES.read_text(encoding="utf-8")
    )


def _turn_event(turn):
    receipt = None
    if turn.raw_text:
        try:
            receipt = json.loads(turn.raw_text)
        except ValueError:
            receipt = turn.raw_text
    return {
        "backend": turn.backend, "session_id": turn.session_id, "worker_state": turn.worker_state,
        "worker_receipt": receipt, "turn": asdict(turn),
    }


def _finish_fields(started, turn, *, head, audit=None, verify=None, salvage=None, failure=None):
    extensions = turn.metrics.get("compaction_extensions", started["compaction_extensions"])
    extensions = min(1, max(0, extensions)) if type(extensions) is int else started["compaction_extensions"]
    return {
        **started, **_turn_event(turn), "head_sha": head, "compaction_extensions": extensions,
        "pinned_oid": audit.get("pinned_oid") if audit else None,
        "fence_ok": bool(audit and audit.get("ok") is True),
        "touched_paths": audit.get("touched_paths", []) if audit else [],
        "full_commits": audit.get("full_commits", []) if audit else [],
        "audit": audit, "verify": verify, "salvage": salvage,
        "ok": not failure, "phase": failure["phase"] if failure else "finished",
        "reason": failure["reason"] if failure else "", "detail": failure["detail"] if failure else "",
    }


def _record_finished(repo, run_id, finished):
    _event(repo, run_id, "round_finished", **finished)


def _salvage(repo, run, state, started, turn):
    wt = Path(state["wt_real"])
    params = _round_params(run, state, started)
    try:
        salvaged = git.salvage_step_commits(repo, wt, **params)
    except Exception as exc:
        salvaged = {"salvaged_count": 0, "rejected_reason": str(exc)}
    head = salvaged.get("salvaged_head_sha") or params["expected_head_sha"]
    failure = _failure(turn.phase, turn.reason or "TURN_INTERRUPTED", turn.detail)
    finished = _finish_fields(started, turn, head=head, salvage=salvaged, failure=failure)
    _record_finished(repo, run["run_id"], finished)
    return finished


def _selected_round(args, run, state):
    latest = _latest_round(state)
    actual = state["active_round_id"] or latest.get("round_id")
    if args.expect_round is not None and args.expect_round != actual:
        raise CommandError("round", "ROUND_CONFLICT", expected=args.expect_round, actual=actual)
    if args.continue_turn and not actual:
        raise CommandError("round", "NO_ROUND_TO_CONTINUE")
    backend = args.backend if args.backend is not None else state["backend"]
    if args.continue_turn and backend != state["backend"]:
        raise CommandError("round", "BACKEND_CONFLICT", "A continuation uses the backend of its current session")
    spec, missing = ledger.validate_slice_spec(state["spec"], require_runnable=False)
    if missing:
        raise CommandError("spec", "SPEC_INCOMPLETE", missing=missing)
    if state["active_round_id"] and not args.continue_turn:
        raise CommandError("round", "ROUND_INTERRUPTED", round_id=actual)
    return backend, spec


def _start_round(args):
    repo, run_id, slice_id = args.repo, args.run_id, args.slice_id
    with ledger.run_lock(repo, run_id):
        run = _read_run(repo, run_id)
        state = _slice(run, slice_id)
        _require_unstaged(run, state, "run")
        _selected_round(args, run, state)
        active = state["active_round_id"]
    if active:
        previous = _latest_round(state)
        if previous.get("round_id", active) != active:
            previous = {}
        recovered = {
            "slice_id": slice_id,
            "round_id": active,
            "backend": previous.get("backend", state["backend"]),
            "tier": previous.get("tier", args.tier),
            "continuation": previous.get("continuation", False),
            "spec": previous.get("spec", state["spec"]),
            "spec_version": previous.get("spec_version", state["spec_version"]),
            "expected_head_sha": previous.get("expected_head_sha", state["head_sha"]),
            "compaction_extensions": previous.get("compaction_extensions", state["compaction_extensions"]),
        }
        interrupted = TurnResult(False, 75, recovered["backend"], state["session_id"],
                                 reason="TURN_INTERRUPTED", can_retry_salvage=True)
        _salvage(repo, run, state, recovered, interrupted)

    with ledger.run_lock(repo, run_id):
        run = _read_run(repo, run_id)
        state = _slice(run, slice_id)
        backend, spec = _selected_round(args, run, state)
        latest = _latest_round(state)
        seq = int(latest["round_id"][1:]) if latest else 0
        started = {
            "slice_id": slice_id, "round_id": f"r{seq + 1}", "spec": spec, "spec_version": state["spec_version"],
            "backend": backend, "tier": args.tier, "expected_head_sha": state["head_sha"],
            "session_id": state["session_id"] if args.continue_turn else None,
            "compaction_extensions": state["compaction_extensions"] if args.continue_turn else 0,
            "continuation": args.continue_turn,
        }
        _event(repo, run_id, "round_started", **started)
    return run, state, started


def _verify_passed(verify):
    return verify.get("ok") is True and verify.get("exit_code") == 0 and verify.get("vacuous") is not True


def _normal_finish(repo, run, state, started, turn):
    if not turn.ok:
        failure = _failure(turn.phase, turn.reason or "TURN_FAILED", turn.detail)
    elif turn.worker_state != "completed":
        phase = "worker" if turn.phase == "turn" and not turn.reason else turn.phase
        failure = _failure(phase, turn.reason or "WORKER_NOT_COMPLETED", turn.detail or turn.summary)
    else:
        failure = None
    if failure:
        finished = _finish_fields(started, turn, head=started["expected_head_sha"], failure=failure)
        _record_finished(repo, run["run_id"], finished)
        return finished

    wt = Path(state["wt_real"])
    params = _round_params(run, state, started)
    expected = params["expected_head_sha"]
    allow_zero = started["continuation"] and expected != run["base_sha"]
    audit = verify = None
    head = expected
    try:
        audit = git.import_and_audit_round(repo, wt, **params, allow_zero_delta=allow_zero)
        if audit.get("ok") is True:
            pinned = audit.get("pinned_oid")
            if (not pinned or pinned == run["base_sha"] or not audit.get("full_commits")
                    or (not audit.get("delta_commits") and not (allow_zero and pinned == expected))):
                audit = {**audit, "ok": False}
                failure = _failure("audit", "NO_STEP_PROGRESS")
            else:
                head = pinned
                verify = git.run_verified_sandbox_cmd(repo, pinned_oid=pinned, verify_cmd=started["spec"]["verify_cmd"])
    except (Exception, KeyboardInterrupt) as exc:
        failure = _failure("verify" if head != expected or audit else "audit", "HOST_CHECK_INTERRUPTED", str(exc))
    if not failure:
        if audit.get("ok") is not True:
            failure = _failure("audit", audit.get("reason") or "FENCE_REJECTED")
        elif not _verify_passed(verify):
            code = "VERIFY_VACUOUS" if verify.get("vacuous") is True else "VERIFY_FAILED"
            failure = _failure("verify", verify.get("reason") or code)
    finished = _finish_fields(started, turn, head=head, audit=audit, verify=verify, failure=failure)
    _record_finished(repo, run["run_id"], finished)
    return finished


def _round_board(repo, run, state, finished):
    stat = receipt_git_stat(str(repo), state["wt_real"], run["base_sha"], finished["head_sha"])
    turn = finished["turn"]
    return format_board(goal=run["goal"], intent=finished["spec"]["intent"], git_stat=stat, metrics=turn["metrics"],
                        assumptions=turn["assumptions"], summary=turn["summary"])


def _run(args):
    repo, run_id, slice_id = args.repo, args.run_id, args.slice_id
    findings = _json_arg(args.findings) if args.findings is not None else []
    if not isinstance(findings, list):
        raise CommandError("arguments", "INVALID_FINDINGS", "Expected a JSON array")
    with ledger.slice_lock(repo, run_id, slice_id, blocking=False):
        run, state, started = _start_round(args)
        wt = Path(state["wt_real"])
        try:
            git.update_step_round_config(wt, run_id=run_id, slice_id=slice_id,
                                         round_id=started["round_id"], scope=started["spec"]["scope"])
            turn = run_turn(TurnRequest(
                backend=started["backend"], tier=args.tier, cwd=str(wt), repo=str(repo),
                prompt=_prompt(run, started, findings=findings, note=args.note), session_id=started["session_id"],
                compaction_extensions=started["compaction_extensions"],
            ))
        except (Exception, KeyboardInterrupt) as exc:
            turn = TurnResult(False, 75, started["backend"], started["session_id"], reason="TURN_INTERRUPTED",
                              detail=str(exc), can_retry_salvage=True)
        if not turn.ok and turn.can_retry_salvage and turn.phase != "preflight" and turn.exit_code != 74:
            finished = _salvage(repo, run, state, started, turn)
        else:
            finished = _normal_finish(repo, run, state, started, turn)

        result = {"run_id": run_id, **finished, "board": _round_board(repo, run, state, finished), "staged": False}
        if args.auto_stage and finished["ok"]:
            try:
                staged = _stage_slice(repo, run_id, slice_id, cleanup=True, expected_round=started["round_id"])
            except CommandError as exc:
                return {**result, **exc.result}
            return {**result, **staged}
        return result


def _verified_round(state, expected_round):
    latest = _latest_round(state)
    if state["active_round_id"] or (expected_round is not None and latest.get("round_id") != expected_round):
        raise CommandError("stage", "ROUND_CONFLICT")
    if latest and latest["spec_version"] != state["spec_version"]:
        raise CommandError("stage", "SPEC_VERSION_CONFLICT", verified=latest["spec_version"],
                           actual=state["spec_version"])
    verify = latest.get("verify") or {}
    pinned = latest.get("pinned_oid")
    if (not pinned or pinned != state["head_sha"] or latest.get("worker_state") != "completed"
            or latest.get("ok") is not True or latest.get("fence_ok") is not True
            or not _verify_passed(verify)):
        raise CommandError("stage", "NO_VERIFIED_ROUND")
    return latest


def _check_clone_head(wt, oid):
    with git.locked_step_repo(wt) as step_repo:
        if git.step_tip(step_repo) != oid:
            raise CommandError("stage", "STEP_HEAD_CONFLICT", str(wt))
        if dirty := git.check_clean_against_step_tip(wt, step_repo):
            raise CommandError("stage", "CLONE_DIRTY", dirty_paths=dirty)


def _cleanup_clone(repo, wt, oid):
    if wt.exists() or wt.is_symlink():
        _check_clone_head(wt, oid)
        git.remove_clone(repo, wt)


def _stage_slice(repo, run_id, slice_id, *, cleanup, expected_round=None):
    with ledger.run_lock(repo, run_id):
        run = _read_run(repo, run_id)
        state = _slice(run, slice_id)
        wt = Path(state["wt_real"])
        pinned = state["staged_oid"]
        round_id = state["staged_round_id"]
        if pinned is None:
            _require_open(run, "stage")
            latest = _verified_round(state, expected_round)
            pinned, round_id = latest["pinned_oid"], latest["round_id"]
            _check_clone_head(wt, pinned)
            git.pin_staged_ref(repo, run_id, slice_id, pinned)
            _event(repo, run_id, "slice_staged", slice_id=slice_id, round_id=round_id, staged_oid=pinned,
                   spec_version=state["spec_version"], touched_paths=latest["touched_paths"])
    result = {"run_id": run_id, "slice_id": slice_id, "staged": True, "staged_oid": pinned, "round_id": round_id}
    if cleanup:
        try:
            _cleanup_clone(repo, wt, pinned)
        except Exception as exc:
            detail = exc.result["reason"] if isinstance(exc, CommandError) else str(exc)
            result.update(_failure("cleanup", "CLONE_CLEANUP_FAILED", detail))
    return result


def _stage(args):
    with ledger.slice_lock(args.repo, args.run_id, args.slice_id, blocking=False):
        return _stage_slice(args.repo, args.run_id, args.slice_id, cleanup=args.cleanup)


def _recast(args):
    repo, run_id, slice_id = args.repo, args.run_id, args.slice_id
    with ledger.slice_lock(repo, run_id, slice_id, blocking=False):
        run = ledger.load_run_state(repo, run_id)
        state = _slice(run, slice_id)
        _require_unstaged(run, state, "recast")
        base_sha = run["base_sha"]
        archive = git.recast_slice_clone(repo, Path(state["wt_real"]), slice_id=slice_id, base_sha=base_sha)
        _event(repo, run_id, "slice_recast", slice_id=slice_id, head_sha=base_sha, base_sha=base_sha,
               archive_ref=archive, reason=args.reason, session_id=None, compaction_extensions=0)
    return {"run_id": run_id, "slice_id": slice_id, "archive_ref": archive, "head_sha": base_sha}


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
                _cleanup_clone(repo, Path(state["wt_real"]), state["staged_oid"])
        except Exception as exc:
            warnings.append({"slice_id": slice_id, "detail": str(exc)})
    return warnings


def _land(args):
    repo, run_id = args.repo, args.run_id
    with ledger.run_lock(repo, run_id):
        run = _read_run(repo, run_id)
        target = run["target_ref"]
        if run["abandoned"]:
            raise CommandError("land", "RUN_CLOSED")
        landed = run["landed"]
        if landed is None:
            slices = _landing_slices(run)
            prepared = run["pending_landing"]
            if prepared is None:
                prepared = git.prepare_and_replay_batch(repo, run_id=run_id, target_ref=target,
                                                        base_sha=run["base_sha"], slices=slices)
                prepared = {**prepared, "target_ref": target}
                _event(repo, run_id, "batch_landing_prepared", **prepared)
            actual = _branch_tip(repo, target)
            new = prepared["landed_oid"]
            old = prepared["current_tip"]
            if actual != new:
                if actual != old:
                    raise CommandError("land", "TARGET_REF_CONFLICT", expected=old, actual=actual, landed_oid=new)
                git.advance_target_branch(repo, target, old, new)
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


def _merge_main(args):
    repo = args.repo
    target = git.branch_ref(repo, args.branch)
    records = ledger.read_merge_records(repo)
    recorded = {run_id for record in records for run_id in record.get("runs", record.get("run_ids", ()))}
    run_ids = []
    for run_id in ledger.list_run_ids(repo):
        if run_id in recorded:
            continue
        run = ledger.load_run_state(repo, run_id)
        landed = run["landed"]
        if landed and run["target_ref"] == target and _is_ancestor(repo, landed["landed_oid"], args.verified_sha):
            run_ids.append(run_id)
    merged = git.merge_child_to_main(repo, args.branch, args.verified_sha, cleanup=args.cleanup)
    # A retry writes to the same record key. Retain its existing attribution.
    prior = next((record for record in records if record.get("verified_sha") == args.verified_sha), {})
    record = ledger.write_merge_record(repo, verified_sha=args.verified_sha,
                                       run_ids=[*prior.get("runs", prior.get("run_ids", ())), *run_ids],
                                       **{key: prior.get(key, merged[key])
                                          for key in ("target_ref", "main_before", "main_after")})
    return {**merged, "run_ids": run_ids, "merge_record": str(record)}


def _changed_paths(before, after):
    old_status, old_stat = before
    status, stat = after
    paths = {
        line[3:] for line in set(old_status.splitlines()) ^ set(status.splitlines()) if len(line) > 3
    }
    paths.update(line.rsplit(" | ", 1)[0].strip() for line in set(old_stat.splitlines()) ^ set(stat.splitlines())
                 if " | " in line)
    return sorted(paths)


def _review(args):
    repo = args.repo
    prompt = Path(args.prompt).expanduser().read_text(encoding="utf-8")
    out = Path(args.out).expanduser().resolve() if args.out else None
    if out is not None and out.is_relative_to(repo):
        raise CommandError("review", "OUTPUT_INSIDE_REVIEW_TREE", str(out))
    before = git.review_tracked_snapshot(repo)
    turn = run_review(backend=args.backend, repo_dir=str(repo), prompt_text=prompt,
                      role=args.mode, effort=args.effort, session_id=args.session)
    result = asdict(turn)
    try:
        after = git.review_tracked_snapshot(repo)
        if after != before:
            result["warning"] = {"reason": "REVIEW_TREE_CHANGED", "paths": _changed_paths(before, after)}
    except Exception as exc:
        result["warning"] = {"reason": "REVIEW_SNAPSHOT_FAILED", "detail": str(exc)}
    if out is not None and turn.ok:
        try:
            out.parent.mkdir(parents=True, exist_ok=True)
            write_private(out, turn.raw_text.encode("utf-8"))
        except OSError as exc:
            result.update(_failure("output", "REVIEW_OUTPUT_WRITE_FAILED", str(exc), out=str(out)))
        else:
            result["out"] = str(out)
    return result


def _status(args):
    if args.run_id:
        return {"run": ledger.load_run_state(args.repo, args.run_id)}
    return {"runs": [ledger.load_run_state(args.repo, run_id) for run_id in ledger.list_run_ids(args.repo)],
            "merges": ledger.read_merge_records(args.repo)}


def _parser():
    parser = JsonParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)

    def sub(name, handler, *positionals, repo=True):
        child = commands.add_parser(name)
        child.set_defaults(handler=handler)
        if repo:
            child.add_argument("repo", type=lambda value: Path(value).expanduser().resolve())
        for positional in positionals:
            child.add_argument(positional)
        return child

    sub("child-create", _child_create, "branch")
    init = sub("batch-init", _batch_init)
    init.add_argument("--branch", required=True)
    init.add_argument("--goal", required=True)
    init.add_argument("--run-id")
    slices = init.add_mutually_exclusive_group(required=True)
    slices.add_argument("--slices")
    slices.add_argument("--slices-file")

    run = sub("run", _run, "run_id", "slice_id")
    run.add_argument("--backend")
    run.add_argument("--tier", default="sol")
    run.add_argument("--auto-stage", action="store_true")
    run.add_argument("--continue", dest="continue_turn", action="store_true")
    run.add_argument("--note", default="")
    run.add_argument("--findings")
    run.add_argument("--expect-round")
    sub("update-spec", _update_spec, "run_id", "slice_id").add_argument("--patch", required=True)
    sub("stage", _stage, "run_id", "slice_id").add_argument("--cleanup", action="store_true")
    sub("recast", _recast, "run_id", "slice_id").add_argument("--reason", default="")
    sub("land-batch", _land, "run_id").add_argument("--cleanup", action="store_true")
    sub("merge-main", _merge_main, "branch", "verified_sha").add_argument("--cleanup", action="store_true")

    review = sub("review", _review)
    review.add_argument("--prompt", required=True)
    review.add_argument("--out")
    review.add_argument("--mode", default="reviewer")
    review.add_argument("--effort")
    review.add_argument("--session")
    review.add_argument("--backend", default=DEFAULT_BACKEND)
    probe = sub("probe", lambda args: probe_backend(args.backend, include_stats=args.stats), repo=False)
    probe.add_argument("--backend", default=DEFAULT_BACKEND)
    probe.add_argument("--stats", action="store_true")
    sub("status", _status).add_argument("run_id", nargs="?")
    sub("gc", lambda args: git.gc_repo(args.repo, apply=args.apply)).add_argument("--apply", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    output = StringIO()
    try:
        try:
            with redirect_stdout(output):
                args = _parser().parse_args(argv)
        except SystemExit as exc:
            result = {"ok": True, "help": output.getvalue()} if exc.code == 0 else _failure("arguments", "INVALID_ARGUMENTS")
        else:
            with redirect_stdout(sys.stderr):
                result = {"ok": True, **args.handler(args)}
    except SystemExit as exc:
        result = _failure("command", "UNEXPECTED_EXIT", str(exc.code))
    except CommandError as exc:
        result = exc.result
    except ledger.LedgerError as exc:
        phase = "lock" if exc.code == "SLICE_LOCK_BUSY" else "ledger"
        result = _failure(phase, exc.code, exc.message)
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        result = _failure("command", "COMMAND_FAILED", str(exc))
    except KeyboardInterrupt:
        result = _failure("command", "INTERRUPTED")
    except Exception as exc:
        result = _failure("command", "INTERNAL_ERROR", str(exc))
    result["ok"] = result["ok"] is True
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":"), default=str))
    return 0 if result["ok"] else 1


def _interrupt(signum, frame):
    raise KeyboardInterrupt


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, _interrupt)
    sys.exit(main())
