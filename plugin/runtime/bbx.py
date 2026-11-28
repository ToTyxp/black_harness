#!/usr/bin/env python3
"""BBX V9.0 unified control-plane CLI (single-line JSON stdout, exit 0/1)."""

from __future__ import annotations

from argparse import ArgumentParser
from contextlib import redirect_stdout, suppress
from dataclasses import asdict
from hashlib import sha256
from io import StringIO
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time
from uuid import uuid4

_RUNTIME_DIR = Path(__file__).resolve().parent
_PLUGIN_ROOT = _RUNTIME_DIR.parent
for _entry in (str(_PLUGIN_ROOT), str(_RUNTIME_DIR), str(_PLUGIN_ROOT / "scripts")):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

from atlas_interfaces import inspect_workspace_atlas
import bbx_git as git
import bbx_ledger as ledger
import bbx_retries
from bbx_adapters import DEFAULT_BACKEND, TurnRequest, TurnResult, format_board, probe_backend, run_review, run_turn
from bbx_git import receipt_git_stat
from bbx_hook_events import project_merge_telemetry
from bbx_pool_home import write_private
from bbx_schema import (
    MAIN_REF, MODULE_ID_RE, SchemaError, _atomic_write_json, _git_ref_oid, _repo_common_git, _worktree_records,
    acquire_shared_locks, get_workspace_state, require_direct_branch, set_workspace_autopilot,
)
from guards import defaults
from guards.bbx_cli_spec import build_bbx_parser
from guards.git_fence import _is_ancestor as _git_is_ancestor

_WORKER_RULES = Path(__file__).resolve().parent / "prompts" / "WORKER_AGENTS.md"
_LAND_RETRY_DELAYS = (0.05, 0.1, 0.2)
_REVIEW_EXCERPT_LIMIT = 600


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
    # A historical landed commit can be pruned after its branch is removed.
    return _git_is_ancestor(str(repo), ancestor, tip)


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
        key = slice_id.casefold()
        if key in seen:
            raise CommandError("batch-init", "DUPLICATE_SLICE", slice_id)
        fields = {key: value for key, value in item.items() if key not in ("slice_id", "backend")}
        if "spec" in fields:
            if len(fields) != 1:
                raise CommandError("batch-init", "AMBIGUOUS_SPEC", slice_id)
            fields = fields["spec"]
        spec, _ = ledger.validate_slice_spec(fields)
        seen.add(key)
        manifest.append({"slice_id": slice_id, "backend": backend, "spec": spec})
    return manifest


def _child_create(args):
    return git.child_create(args.repo, args.branch)


def _check_managed_run_id(repo, run_id):
    path = git._managed_path(repo, git._repo_runs(repo) / run_id)
    with suppress(FileNotFoundError):
        for sibling in path.parent.iterdir():
            if sibling.name != run_id and sibling.name.casefold() == run_id.casefold():
                raise CommandError("batch-init", "RUN_ID_CASE_CONFLICT", f"{run_id!r} conflicts with {sibling.name!r}")


def _batch_init(args):
    repo = args.repo
    if args.slices_file is not None:
        with Path(args.slices_file).expanduser().open(encoding="utf-8") as stream:
            items = json.load(stream)
    else:
        items = _json_arg(args.slices)
    manifest = _manifest(items)
    planned_slices = [item["slice_id"] for item in manifest]
    run_id = ledger._identifier(args.run_id or uuid4().hex)
    if run_id.casefold() == "children":
        raise CommandError("batch-init", "BAD_ID", "Run ID collides with the managed children directory")
    try:
        target_ref = git.branch_ref(repo, args.branch)
        for slice_id in planned_slices:
            git.branch_ref(repo, f"work/{run_id}/{slice_id}")
    except SchemaError as exc:
        raise CommandError("batch-init", exc.code, exc.message) from exc

    with ledger.run_lock(repo, run_id):
        events = ledger.read_events(repo, run_id)
        if events:
            first = events[0]
            recorded = first.get("slice_manifest")
            if (not recorded or _manifest(recorded) != manifest or first.get("goal") != args.goal
                    or first.get("target_ref") != target_ref):
                raise CommandError("batch-init", "RUN_MANIFEST_CONFLICT", run_id)
            run = ledger.project_run(events)
            base_sha = run["base_sha"]
            complete = all(item["slice_id"] in run["slices"] for item in manifest)
            if (instance_id := run["instance_id"]) is not None:
                current = ledger.read_branch_instance(repo, target_ref)
                if current != instance_id and (current is not None or not complete):
                    raise CommandError("batch-init", "BRANCH_INSTANCE_MISMATCH", target_ref)
            if complete:
                return {"run_id": run_id, "run": run}
            _require_open(run, "batch-init")
        else:
            _check_managed_run_id(repo, run_id)
            child = git.child_create(repo, args.branch)
            base_sha = child["base_sha"]
            _event(repo, run_id, "run_created", target_ref=target_ref, base_sha=base_sha,
                   instance_id=child["instance_id"], goal=args.goal,
                   planned_slices=planned_slices, slice_manifest=manifest)

    for item in manifest:
        slice_id = item["slice_id"]
        with ledger.slice_lock(repo, run_id, slice_id, blocking=True):
            if slice_id in ledger.load_run_state(repo, run_id)["slices"]:
                continue
            scope = item["spec"].get("scope")
            wt = git.create_slice_clone(repo, run_id=run_id, slice_id=slice_id, base_sha=base_sha,
                                        target_ref=target_ref, scope=scope if isinstance(scope, dict) and scope else None)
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


def _prompt(run, state, started, *, findings, note):
    task = {
        "run_id": run["run_id"], "slice_id": started["slice_id"], "round_id": started["round_id"],
        "goal": run["goal"], "base_sha": run["base_sha"], "expected_head_sha": started["expected_head_sha"],
        "spec_version": started["spec_version"], **started["spec"], "findings": findings, "note": note,
    }
    mismatch = git.step_unimported_commits(state["wt_real"], started["expected_head_sha"])
    if mismatch is not None:
        task["step_head_mismatch"] = mismatch
    prompt = (
        "Follow the worker rules for this round. Use the round's slice_id in commit trailers.\n"
        "Use context_refs as repository-relative references. Commit progress with ./.task-tmp/bbx-step-git.\n"
        "Return only the V9 worker receipt with state (completed, blocked, or failed), summary, and assumptions.\n"
        "The frozen verify_cmd is the verification ceiling for this slice.\n"
        "The host records real commits and independently reruns verify_cmd against the imported commit.\n\n"
        + json.dumps(task, ensure_ascii=False, indent=2)
    )
    if started["backend"] != DEFAULT_BACKEND:
        prompt += "\n\n" + _WORKER_RULES.read_text(encoding="utf-8")
    return prompt


def _turn_event(turn):
    receipt = None
    if turn.raw_text:
        try:
            receipt = json.loads(turn.raw_text)
        except ValueError:
            receipt = turn.raw_text
    turn_data = asdict(turn)
    turn_data.pop("preflight_event_id")
    return {
        "backend": turn.backend, "session_id": turn.session_id, "worker_state": turn.worker_state,
        "worker_receipt": receipt, "turn": turn_data,
    }


def _finish_fields(started, turn, *, head, audit=None, verify=None, salvage=None, failure=None):
    extensions = turn.metrics.get("compaction_extensions", started["compaction_extensions"])
    max_extensions = defaults.DEFAULT_MAX_SOL_EXTENSIONS
    extensions = min(max_extensions, max(0, extensions)) if type(extensions) is int else started["compaction_extensions"]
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


_REVERIFY_METRICS = {"output_tokens": 0, "input_tokens": 0, "cached_input_tokens": 0}


def _record_finished(repo, run_id, finished, *, started_at):
    # The start event already holds the frozen spec and dispatch parameters.
    finished["duration_ms"] = (
        None if started_at is None else max(0, int((time.monotonic() - started_at) * 1000))
    )
    fields = {key: finished[key] for key in (
        "slice_id", "round_id", "backend", "session_id", "worker_state", "head_sha", "compaction_extensions",
        "pinned_oid", "fence_ok", "touched_paths", "full_commits", "audit", "verify", "salvage",
        "ok", "phase", "reason", "detail", "duration_ms",
    )}
    if "dispatch_kind" in finished:
        fields["dispatch_kind"] = finished["dispatch_kind"]
    turn = finished["turn"]
    receipt = None
    if turn["ok"] and turn.get("worker_state") is not None:
        receipt = {"state": turn["worker_state"], "summary": turn["summary"], "assumptions": turn["assumptions"]}
    elif turn.get("reason") == "receipt_invalid":
        receipt = turn["raw_text"]
    event_turn = {key: turn[key] for key in ("ok", "exit_code", "skipped_worker") if key in turn}
    metrics = finished.get("metrics", turn.get("metrics", {}))
    _event(repo, run_id, "round_finished", **fields, worker_receipt=receipt,
           turn=event_turn, metrics=metrics)
    with suppress(Exception):
        bbx_retries.record_round_retry(repo, run_id, finished["slice_id"], finished["round_id"])


def _salvage(repo, run, state, started, turn, *, failure=None):
    wt = Path(state["wt_real"])
    params = _round_params(run, state, started)
    try:
        salvaged = git.salvage_step_commits(repo, wt, **params)
    except Exception as exc:
        salvaged = {"salvaged_count": 0, "rejected_reason": str(exc)}
    head = salvaged.get("salvaged_head_sha") or params["expected_head_sha"]
    if failure is None:
        failure = _failure(turn.phase, turn.reason or "TURN_INTERRUPTED", turn.detail)
    return _finish_fields(started, turn, head=head, salvage=salvaged, failure=failure)


def _runnable_spec(state):
    spec, missing = ledger.validate_slice_spec(state["spec"])
    if missing:
        raise CommandError("spec", "SPEC_INCOMPLETE", missing=missing)
    return spec


def _selected_round(args, state):
    latest = _latest_round(state)
    actual = state["active_round_id"] or latest.get("round_id")
    if args.expect_round is not None and args.expect_round != actual:
        raise CommandError("round", "ROUND_CONFLICT", expected=args.expect_round, actual=actual)
    if args.continue_turn and not actual:
        raise CommandError("round", "NO_ROUND_TO_CONTINUE")
    default_backend = latest.get("backend", state["backend"]) if args.continue_turn else state["backend"]
    backend = args.backend if args.backend is not None else default_backend
    if args.continue_turn and backend != default_backend:
        raise CommandError("round", "BACKEND_CONFLICT", "A continuation uses the backend of its current session")
    spec = _runnable_spec(state)
    if state["active_round_id"] and not args.continue_turn:
        raise CommandError("round", "ROUND_INTERRUPTED", round_id=actual)
    return backend, spec


def _recover_interrupted_round(repo, run, state, active, *, fallback_tier):
    slice_id = state["slice_id"]
    previous = _latest_round(state)
    if previous.get("round_id", active) != active:
        previous = {}
    recovered = {
        "slice_id": slice_id,
        "round_id": active,
        "backend": previous.get("backend", state["backend"]),
        "tier": previous.get("tier", fallback_tier),
        "continuation": previous.get("continuation", False),
        "spec": previous.get("spec", state["spec"]),
        "spec_version": previous.get("spec_version", state["spec_version"]),
        "expected_head_sha": previous.get("expected_head_sha", state["head_sha"]),
        "compaction_extensions": previous.get("compaction_extensions", state["compaction_extensions"]),
    }
    if previous.get("dispatch_kind") == "reverify":
        metrics = dict(_REVERIFY_METRICS)
        interrupted = TurnResult(False, 75, recovered["backend"], previous.get("session_id", state["session_id"]),
                                 reason="TURN_INTERRUPTED", metrics=metrics, can_retry_salvage=False)
        recovered["dispatch_kind"] = "reverify"
        finished = _finish_fields(recovered, interrupted, head=state["head_sha"],
                                  failure=_failure("verify", "TURN_INTERRUPTED"))
        finished["turn"] = {"ok": False, "exit_code": 75, "skipped_worker": True}
        finished["metrics"] = metrics
    else:
        interrupted = TurnResult(False, 75, recovered["backend"], previous.get("session_id", state["session_id"]),
                                 reason="TURN_INTERRUPTED", can_retry_salvage=True)
        finished = _salvage(repo, run, state, recovered, interrupted)
    _record_finished(repo, run["run_id"], finished, started_at=None)


def _start_round(args, *, findings, note):
    repo, run_id, slice_id = args.repo, args.run_id, args.slice_id
    with ledger.run_lock(repo, run_id):
        run = _read_run(repo, run_id)
        state = _slice(run, slice_id)
        _require_unstaged(run, state, "run")
        _selected_round(args, state)
        active = state["active_round_id"]
    if active:
        _recover_interrupted_round(repo, run, state, active, fallback_tier=args.tier)

    with ledger.run_lock(repo, run_id):
        run = _read_run(repo, run_id)
        state = _slice(run, slice_id)
        backend, spec = _selected_round(args, state)
        latest = _latest_round(state)
        seq = int(latest["round_id"][1:]) if latest else 0
        session_id = state["session_id"]
        if args.continue_turn and session_id is not None:
            session_id = latest.get("session_id", session_id)
        started = {
            "slice_id": slice_id, "round_id": f"r{seq + 1}", "spec": spec, "spec_version": state["spec_version"],
            "backend": backend, "tier": args.tier, "expected_head_sha": state["head_sha"],
            "session_id": session_id if args.continue_turn else None,
            "compaction_extensions": state["compaction_extensions"] if args.continue_turn else 0,
            "continuation": args.continue_turn,
        }
        _event(repo, run_id, "round_started", **started, findings=findings, note=note)
    return run, state, started


def _verify_passed(verify):
    return verify.get("ok") is True and verify.get("exit_code") == 0 and verify.get("vacuous") is not True


def _normal_finish(repo, run, state, started, turn):
    if not turn.ok:
        failure = _failure(turn.phase, turn.reason or "TURN_FAILED", turn.detail)
        return _finish_fields(started, turn, head=started["expected_head_sha"], failure=failure)
    elif turn.worker_state != "completed":
        phase = "worker" if turn.phase == "turn" and not turn.reason else turn.phase
        failure = _failure(phase, turn.reason or "WORKER_NOT_COMPLETED", turn.detail or turn.summary)
        return _salvage(repo, run, state, started, turn, failure=failure)

    allow_zero_delta = started["continuation"] and started["expected_head_sha"] != run["base_sha"]
    return _audit_and_verify(repo, run, state, started, turn, allow_zero_delta=allow_zero_delta)


def _audit_and_verify(repo, run, state, started, turn, *, allow_zero_delta, require_zero_delta=False):
    wt = Path(state["wt_real"])
    params = _round_params(run, state, started)
    expected = params["expected_head_sha"]
    audit = verify = salvage = failure = None
    head = expected
    try:
        audit = git.import_and_audit_round(repo, wt, **params, allow_zero_delta=allow_zero_delta,
                                          require_zero_delta=require_zero_delta)
        pinned = audit.get("pinned_oid")
        delta = audit.get("delta_commits")
        if audit.get("ok") is True:
            if (not pinned or pinned == run["base_sha"] or not audit.get("full_commits")
                    or (not delta and not (allow_zero_delta and pinned == expected))):
                audit = {**audit, "ok": False}
                failure = _failure("audit", "NO_STEP_PROGRESS")
            else:
                head = pinned
                verify = git.run_verified_sandbox_cmd(repo, pinned_oid=pinned, verify_cmd=started["spec"]["verify_cmd"])
        elif (audit.get("ok") is False and not audit.get("violations") and audit.get("dirty_paths")
              and audit.get("commits_audited") is True and pinned and delta and pinned != expected):
            head = pinned
            salvage = {"salvaged_count": len(delta), "previous_head_sha": expected,
                       "salvaged_head_sha": pinned, "rejected_reason": None}
    except (Exception, KeyboardInterrupt) as exc:
        failure = _failure("verify" if head != expected or audit else "audit", "HOST_CHECK_INTERRUPTED", str(exc))
    if not failure:
        if audit.get("ok") is not True:
            failure = _failure("audit", audit.get("reason") or "FENCE_REJECTED")
        elif not _verify_passed(verify):
            code = "VERIFY_VACUOUS" if verify.get("vacuous") is True else "VERIFY_FAILED"
            failure = _failure("verify", verify.get("reason") or code)
    return _finish_fields(started, turn, head=head, audit=audit, verify=verify, salvage=salvage, failure=failure)


def _round_board(repo, run, state, started, turn, head):
    stat = receipt_git_stat(str(repo), state["wt_real"], run["base_sha"], head)
    return format_board(goal=run["goal"], intent=started["spec"]["intent"], git_stat=stat, metrics=turn.metrics,
                        assumptions=turn.assumptions, summary=turn.summary)


def _auto_stage_round(args, result):
    if not args.auto_stage or not result["ok"]:
        return result
    try:
        staged = _stage_slice(args.repo, args.run_id, args.slice_id, cleanup=True, expected_round=result["round_id"])
    except CommandError as exc:
        return {**result, **exc.result}
    return {**result, **staged}


def _run(args):
    started_at = time.monotonic()
    repo, run_id, slice_id = args.repo, args.run_id, args.slice_id
    findings = _json_arg(args.findings) if args.findings is not None else []
    if not isinstance(findings, list):
        raise CommandError("arguments", "INVALID_FINDINGS", "Expected a JSON array")
    with ledger.slice_lock(repo, run_id, slice_id, blocking=False):
        run, state, started = _start_round(args, findings=findings, note=args.note)
        wt = Path(state["wt_real"])
        try:
            git.update_step_round_config(wt, run_id=run_id, slice_id=slice_id,
                                         round_id=started["round_id"], scope=started["spec"]["scope"])
            turn = run_turn(TurnRequest(
                backend=started["backend"], tier=args.tier, cwd=str(wt), repo=str(repo),
                prompt=_prompt(run, state, started, findings=findings, note=args.note), session_id=started["session_id"],
                compaction_extensions=started["compaction_extensions"],
            ))
        except (Exception, KeyboardInterrupt) as exc:
            turn = TurnResult(False, 75, started["backend"], started["session_id"], reason="TURN_INTERRUPTED",
                              detail=str(exc), can_retry_salvage=True)
        if not turn.ok and turn.can_retry_salvage and turn.phase != "preflight" and turn.exit_code != 74:
            finished = _salvage(repo, run, state, started, turn)
        else:
            finished = _normal_finish(repo, run, state, started, turn)
        _record_finished(repo, run_id, finished, started_at=started_at)

        board = _round_board(repo, run, state, started, turn, finished["head_sha"])
        result = {"run_id": run_id, **finished, "board": board, "staged": False}
        if turn.preflight_event_id:
            result["preflight_event_id"] = turn.preflight_event_id
        return _auto_stage_round(args, result)


def _start_reverify(args):
    repo, run_id, slice_id = args.repo, args.run_id, args.slice_id
    with ledger.run_lock(repo, run_id):
        run = _read_run(repo, run_id)
        state = _slice(run, slice_id)
        _require_unstaged(run, state, "reverify")
        latest = _latest_round(state)
        active = state["active_round_id"]
        actual = active or latest.get("round_id")
        if args.expect_round is not None and args.expect_round != actual:
            raise CommandError("round", "ROUND_CONFLICT", expected=args.expect_round, actual=actual)
        if active and latest.get("dispatch_kind") != "reverify":
            raise CommandError("round", "ROUND_INTERRUPTED", round_id=active)
    if active:
        _recover_interrupted_round(repo, run, state, active, fallback_tier=latest.get("tier", "sol"))
    with ledger.run_lock(repo, run_id):
        run = _read_run(repo, run_id)
        state = _slice(run, slice_id)
        _require_unstaged(run, state, "reverify")
        if active := state["active_round_id"]:
            raise CommandError("round", "ROUND_INTERRUPTED", round_id=active)
        latest = _latest_round(state)
        actual = latest.get("round_id")
        if args.expect_round is not None and args.expect_round != actual:
            raise CommandError("round", "ROUND_CONFLICT", expected=args.expect_round, actual=actual)
        spec = _runnable_spec(state)
        head = state["head_sha"]
        if head == run["base_sha"] or not any(
            row.get("head_sha") == head and row.get("pinned_oid") == head and row.get("worker_state") == "completed"
            for row in state["rounds"]
        ):
            raise CommandError("reverify", "NO_COMPLETED_CANDIDATE", "The current head has no completed worker round")
        seq = int(actual[1:])
        started = {
            "slice_id": slice_id, "round_id": f"r{seq + 1}", "dispatch_kind": "reverify",
            "spec": spec, "spec_version": state["spec_version"], "backend": state["backend"],
            "tier": latest.get("tier", "sol"), "expected_head_sha": head, "session_id": state["session_id"],
            "compaction_extensions": state["compaction_extensions"], "continuation": True,
        }
        _event(repo, run_id, "round_started", **started, findings=[], note=args.note)
    return run, state, started


def _reverify(args):
    started_at = time.monotonic()
    repo, run_id, slice_id = args.repo, args.run_id, args.slice_id
    with ledger.slice_lock(repo, run_id, slice_id, blocking=False):
        run, state, started = _start_reverify(args)
        metrics = dict(_REVERIFY_METRICS)
        turn = TurnResult(True, 0, started["backend"], started["session_id"], worker_state="completed", metrics=metrics)
        try:
            git.update_step_round_config(state["wt_real"], run_id=run_id, slice_id=slice_id,
                                         round_id=started["round_id"], scope=started["spec"]["scope"])
        except (Exception, KeyboardInterrupt) as exc:
            finished = _finish_fields(started, turn, head=state["head_sha"],
                                      failure=_failure("audit", "HOST_CHECK_INTERRUPTED", str(exc)))
        else:
            finished = _audit_and_verify(repo, run, state, started, turn, allow_zero_delta=True, require_zero_delta=True)
        finished["turn"] = {"ok": True, "exit_code": 0, "skipped_worker": True}
        finished["metrics"] = metrics
        _record_finished(repo, run_id, finished, started_at=started_at)
        return _auto_stage_round(args, {"run_id": run_id, **finished, "staged": False})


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
        git.remove_clone(repo, wt, expected_tip=oid)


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
    result = {"ok": True, "run_id": run_id, "slice_id": slice_id, "staged": True,
              "staged_oid": pinned, "round_id": round_id}
    if cleanup:
        try:
            _cleanup_clone(repo, wt, pinned)
        except Exception as exc:
            if isinstance(exc, (SchemaError, ledger.LedgerError)):
                warning = {"reason": exc.code, "detail": exc.message}
            elif isinstance(exc, CommandError):
                warning = {key: value for key, value in exc.result.items() if key not in ("ok", "phase")}
            else:
                warning = {"reason": "CLONE_CLEANUP_FAILED", "detail": str(exc)}
            result["warnings"] = [warning]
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
        wt = Path(state["wt_real"])
        audit = {}
        if not args.reason.strip() and (excerpt := git.read_recast_notes_excerpt(wt)):
            audit["recast_notes_excerpt"] = excerpt
        archive = git.recast_slice_clone(repo, wt, slice_id=slice_id, base_sha=base_sha)
        _event(repo, run_id, "slice_recast", slice_id=slice_id, head_sha=base_sha, base_sha=base_sha,
               archive_ref=archive, reason=args.reason, session_id=None, compaction_extensions=0, **audit)
        git.clear_pending_recast(wt)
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


def _review_git(repo, *args):
    return subprocess.check_output(
        ["git", "--no-replace-objects", "--literal-pathspecs", "-C", str(repo), "-c", "core.fsmonitor=false", *args]
    )


def _review_status(repo):
    status = _review_git(repo, "--no-optional-locks", "status", "--porcelain", "-z", "--no-renames")
    return {os.fsdecode(entry[3:]): entry[:2] for entry in status.split(b"\0") if entry}


def _review_patch_digests(patch):
    entries = map(json.loads, patch.splitlines())
    return {entry["path"]: (entry["staged"], entry["unstaged"]) for entry in entries}


def _changed_paths(repo, before, after, old_patch, new_patch):
    old_head, old_paths = before
    head, new_paths = after
    paths = {path for path in old_paths.keys() | new_paths.keys() if old_paths.get(path) != new_paths.get(path)}
    if old_patch != new_patch:
        old_digests = _review_patch_digests(old_patch)
        new_digests = _review_patch_digests(new_patch)
        paths.update(path for path in old_digests.keys() | new_digests.keys()
                     if old_digests.get(path) != new_digests.get(path))
    if head != old_head:
        if head and old_head:
            names = _review_git(repo, "diff", "--name-only", "--no-renames", "-z", old_head, head, "--")
        else:
            names = _review_git(repo, "ls-tree", "-rz", "--name-only", head or old_head)
        paths.update(os.fsdecode(name) for name in names.split(b"\0") if name)
    return sorted(paths)


def _review_target(repo):
    with suppress(subprocess.CalledProcessError):
        ref = os.fsdecode(_review_git(repo, "symbolic-ref", "-q", "HEAD")).removesuffix("\n")
        if ref.startswith("refs/heads/"):
            return ref
    return None


def _write_review_ref(repo, target, instance_id, head, mode, result, prompt, output):
    with suppress(OSError, ledger.LedgerError, SchemaError):
        ledger.write_review_record(repo, {
            "schema": "bbx.review_ref.v1", "review_id": f"rev_{uuid4().hex[:12]}", "ts": ledger._utc_now(),
            "target_ref": target, "instance_id": instance_id, "head_sha": head or None,
            "mode": mode, "ok": result["ok"], "warning": result.get("warning"),
            "prompt_digest": sha256(prompt.encode("utf-8")).hexdigest(), "prompt_excerpt": prompt[:_REVIEW_EXCERPT_LIMIT],
            "output_digest": sha256(output.encode("utf-8")).hexdigest(), "output_excerpt": output[:_REVIEW_EXCERPT_LIMIT],
        })


def _review(args):
    repo = Path(os.fsdecode(_review_git(args.repo, "rev-parse", "--show-toplevel")).removesuffix("\n"))
    prompt = Path(args.prompt).expanduser().read_text(encoding="utf-8")
    out = Path(args.out).expanduser().resolve() if args.out else None
    if out is not None:
        worktrees = [Path(path) for path, _ in _worktree_records(str(repo))]
        if common := _repo_common_git(str(repo)):
            worktrees.append(Path(common))
        if any(out.is_relative_to(path) for path in worktrees):
            raise CommandError("review", "OUTPUT_INSIDE_REVIEW_TREE", str(out))
    status_before = (_git_ref_oid(str(repo), "HEAD"), _review_status(repo))
    target = _review_target(repo)
    instance_id = None
    if target is not None:
        with suppress(OSError, ledger.LedgerError, SchemaError):
            instance_id = ledger.read_branch_instance(repo, target)
    before = git.review_tracked_snapshot(repo)
    turn = run_review(backend=args.backend, repo_dir=str(repo), prompt_text=prompt,
                      role=args.mode, effort=args.effort, session_id=args.session,
                      **({"model": args.model} if args.model else {}))
    result = asdict(turn)
    if not turn.preflight_event_id:
        result.pop("preflight_event_id")
    try:
        status_after = (_git_ref_oid(str(repo), "HEAD"), _review_status(repo))
        after = git.review_tracked_snapshot(repo)
        if after != before or status_after != status_before:
            result["warning"] = {"reason": "REVIEW_TREE_CHANGED", "paths": _changed_paths(
                repo, status_before, status_after, before[1], after[1],
            )}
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
    _write_review_ref(repo, target, instance_id, status_before[0], args.mode, result, prompt, turn.raw_text)
    return result


def _status_slice(state):
    view = {key: value for key, value in state.items() if key != "recast_notes_excerpt"}
    if isinstance(recast := view.get("recast"), dict):
        view["recast"] = {key: value for key, value in recast.items() if key != "recast_notes_excerpt"}
    view["rounds"] = [
        {key: value for key, value in entry.items() if key not in ("findings", "note")}
        for entry in state["rounds"]
    ]
    return view


def _status_landing(entry, slice_id):
    if not isinstance(entry, dict):
        return entry
    view = dict(entry)
    if isinstance(view.get("commit_map"), list):
        view["commit_map"] = [
            item for item in view["commit_map"] if isinstance(item, dict) and item.get("slice_id") == slice_id
        ]
    if isinstance(view.get("slice_heads"), dict):
        view["slice_heads"] = {k: v for k, v in view["slice_heads"].items() if k == slice_id}
    return view


def _status_run(run, *, slice_id=None):
    if slice_id is not None:
        return {
            **run,
            "planned_slices": [slice_id],
            "pending_landing": _status_landing(run.get("pending_landing"), slice_id),
            "landed": _status_landing(run.get("landed"), slice_id),
            "slices": {slice_id: _status_slice(_slice(run, slice_id))},
        }
    slices = {sid: _status_slice(state) for sid, state in run["slices"].items()}
    return {**run, "slices": slices}


def _status(args):
    if args.run_id is not None:
        run = ledger.load_run_state(args.repo, args.run_id, readonly=True)
        return {"run": _status_run(run, slice_id=args.slice_id)}
    runs = [_status_run(ledger.load_run_state(args.repo, run_id, readonly=True))
            for run_id in ledger.list_run_ids(args.repo)]
    merges = [
        {key: value for key, value in record.items() if key != "intent_source"}
        for record in ledger.read_merge_records(args.repo)
    ]
    return {"runs": runs, "merges": merges}


def _atlas(args):
    scopes = tuple(filter(None, re.split(r"[,\s]+", args.scope or "")))
    atlas = inspect_workspace_atlas(str(args.repo), scopes=scopes, diagnose=args.diagnose, refresh=args.refresh)
    if not atlas["ok"]:
        return atlas
    result = dict(atlas) if args.as_json else {"markdown": atlas["markdown"]}
    if args.diagnose:
        result["diagnostics"] = atlas["diagnostics"]
    if args.refresh and "refresh_status" in atlas:
        result["refresh_status"] = atlas["refresh_status"]
    if args.out:
        out = Path(args.out).expanduser().resolve()
        content = json.dumps(atlas, ensure_ascii=False, indent=2) + "\n" if args.as_json else atlas["markdown"]
        out.parent.mkdir(parents=True, exist_ok=True)
        write_private(out, content.encode("utf-8"))
        result = {**result, "out": str(out)}
    return result


def _autopilot(args):
    if args.state == "status":
        return get_workspace_state(str(args.repo), persist_migration=False)
    return set_workspace_autopilot(str(args.repo), {"on": True, "off": False, "toggle": None}[args.state])


def _retry_report(args):
    try:
        if args.days is None:
            days = None if args.since is not None else defaults.DEFAULT_RETRY_REPORT_DAYS
        else:
            days = int(args.days)
            if days <= 0:
                raise ValueError
    except ValueError as exc:
        raise CommandError("arguments", "INVALID_ARGUMENTS", "--days must be a positive integer") from exc
    repo = Path(args.repo).expanduser().resolve() if args.repo else None
    try:
        report = bbx_retries.build_retry_report(repo=repo, days=days, since=args.since, until=args.until)
    except ValueError as exc:
        raise CommandError("arguments", "INVALID_ARGUMENTS", str(exc)) from exc
    result = dict(report) if args.as_json else {
        "markdown": bbx_retries.render_retry_report_markdown(report), "totals": report["totals"],
    }
    if args.out:
        out = Path(args.out).expanduser().resolve()
        content = json.dumps(report, ensure_ascii=False, indent=2) + "\n" if args.as_json else result["markdown"]
        out.parent.mkdir(parents=True, exist_ok=True)
        write_private(out, content.encode("utf-8"))
    return result


def _parser():
    return build_bbx_parser(JsonParser, {
        "child-create": _child_create,
        "batch-init": _batch_init,
        "run": _run,
        "reverify": _reverify,
        "update-spec": _update_spec,
        "stage": _stage,
        "recast": _recast,
        "land-batch": _land,
        "merge-main": _merge_main,
        "review": _review,
        "atlas": _atlas,
        "autopilot": _autopilot,
        "probe": lambda args: probe_backend(args.backend, include_stats=args.stats),
        "status": _status,
        "gc": lambda args: git.gc_repo(args.repo, apply=args.apply),
        "retry-report": _retry_report,
    }, description=__doc__)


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
    except SchemaError as exc:
        result = _failure("command", exc.code, exc.message)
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
