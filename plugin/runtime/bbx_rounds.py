"""Batch setup, slice rounds, and the run status projection."""

from __future__ import annotations

from contextlib import suppress
from dataclasses import asdict
import json
from pathlib import Path
import sys
import time
from uuid import uuid4

import bbx_git as git
import bbx_ledger as ledger
import bbx_retries
from bbx_adapters import DEFAULT_BACKEND, TurnRequest, TurnResult, format_board, run_turn
from bbx_errors import CommandError, failure_payload
from bbx_schema import MODULE_ID_RE, SchemaError
from guards import defaults

_WORKER_RULES = Path(__file__).resolve().parent / "prompts" / "WORKER_AGENTS.md"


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
        **{key: value for key, value in started.items() if key != "findings"},
        **_turn_event(turn), "head_sha": head, "compaction_extensions": extensions,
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
        failure = failure_payload(turn.phase, turn.reason or "TURN_INTERRUPTED", turn.detail)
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
                                  failure=failure_payload("verify", "TURN_INTERRUPTED"))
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
            "continuation": args.continue_turn, "findings": findings,
        }
        _event(repo, run_id, "round_started", **started, note=note)
    return run, state, started


def _verify_passed(verify):
    return verify.get("ok") is True and verify.get("exit_code") == 0 and verify.get("vacuous") is not True


def _normal_finish(repo, run, state, started, turn):
    if not turn.ok:
        failure = failure_payload(turn.phase, turn.reason or "TURN_FAILED", turn.detail)
        return _finish_fields(started, turn, head=started["expected_head_sha"], failure=failure)
    elif turn.worker_state != "completed":
        phase = "worker" if turn.phase == "turn" and not turn.reason else turn.phase
        failure = failure_payload(phase, turn.reason or "WORKER_NOT_COMPLETED", turn.detail or turn.summary)
        return _salvage(repo, run, state, started, turn, failure=failure)

    allow_zero_delta = (
        started["continuation"] and not started.get("findings") and started["expected_head_sha"] != run["base_sha"]
    )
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
                failure = failure_payload("audit", "NO_STEP_PROGRESS")
            else:
                head = pinned
                verify = git.run_verified_sandbox_cmd(repo, pinned_oid=pinned, verify_cmd=started["spec"]["verify_cmd"])
        elif (audit.get("ok") is False and not audit.get("violations") and audit.get("dirty_paths")
              and audit.get("commits_audited") is True and pinned and delta and pinned != expected):
            head = pinned
            salvage = {"salvaged_count": len(delta), "previous_head_sha": expected,
                       "salvaged_head_sha": pinned, "rejected_reason": None}
    except (Exception, KeyboardInterrupt) as exc:
        failure = failure_payload("verify" if head != expected or audit else "audit", "HOST_CHECK_INTERRUPTED", str(exc))
    if not failure:
        if audit.get("ok") is not True:
            detail = ""
            if (expected != run["base_sha"] and turn.worker_state == "completed"
                    and any(item.startswith("EMPTY_CHAIN:") for item in audit.get("violations", []))):
                detail = "The round produced zero commits. Use bbx.py reverify to verify the current candidate again."
            failure = failure_payload("audit", audit.get("reason") or "FENCE_REJECTED", detail)
        elif not _verify_passed(verify):
            code = "VERIFY_VACUOUS" if verify.get("vacuous") is True else "VERIFY_FAILED"
            failure = failure_payload("verify", verify.get("reason") or code)
    return _finish_fields(started, turn, head=head, audit=audit, verify=verify, salvage=salvage, failure=failure)


def _round_board(repo, run, state, started, turn, head):
    stat = git.receipt_git_stat(str(repo), state["wt_real"], run["base_sha"], head)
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
                                      failure=failure_payload("audit", "HOST_CHECK_INTERRUPTED", str(exc)))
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
            git.cleanup_clone(repo, wt, pinned)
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
