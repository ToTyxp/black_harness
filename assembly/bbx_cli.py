#!/usr/bin/env python3
"""Headless BBX V10 CLI router assembled exclusively from contract ports."""

from __future__ import annotations

from argparse import ArgumentParser, Namespace
from contextlib import ExitStack, contextmanager, nullcontext, suppress
from dataclasses import asdict, fields, replace
import math
import os
from pathlib import Path
from stat import S_ISREG
import signal
import subprocess
import sys
import threading
import time
from typing import Any, Mapping, Sequence
from uuid import uuid4

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from assembly.bbx_job_host import launch_jobs
from assembly.confirmation import confirm_merge
from assembly.container import (
    RuntimeContainer, agy_brain_dir, build_runtime, find_agy_session, merge_receipt_key,
    occ_writer, record_codex_turn_event, record_rejection, record_repo_registration,
    record_worker_audit, review_branch, safe_append_event,
)
from contracts.cli.cli_contract import (
    CLI_CONTRACT_VERSION, CONSULT_INLINE_TEXT_BYTES, MCP_CALL_TIMEOUT_SEC, MCP_SHUTDOWN_GRACE_SEC,
    build_bbx_parser, decode_bbx_namespace,
    extract_mcp_verify_cmds, validate_bbx_decoded_options,
)
from contracts.cli.receipt_contract import encode_cli_receipt
from contracts.primitives.json_strict import load_json_strict, loads_strict
from contracts.primitives.runtime_env import (
    OutputProfile, clean_git_env, consume_output_profile, expand_host_path, resolve_cache_dir,
)
from contracts.primitives.text_budget import clip_utf8
from contracts.ports.ledger_contract import FactEventInput
from contracts.policies.model_policy import RoleTurnPolicy, resolve_role_turn_policy
from contracts.ports.review_contract import ReviewRequest
from contracts.ports.runner_contract import PoolLiveSnapshot, TurnRequest, turn_cancel_check
from contracts.ports.worktree_contract import (
    BranchContract, CONSULT_ARCHIVE_DIR, DEFAULT_SLICE_MAX_ATTEMPTS, DEFAULT_WAIT_TIMEOUT_SEC, VERIFY_TIMEOUT_SEC, MergeReceipt,
)
from vocab import MAIN_REF, BbxError, parse_commit_oid, short_branch_name


class _JsonArgumentParser(ArgumentParser):
    def error(self, message: str) -> None:
        raise BbxError("cli", "INVALID_ARGUMENTS", message, exit_code=2)


def _parse_expect_round(raw: str | None) -> int | None:
    if raw is None or raw == "":
        return None
    digits = raw.strip().removeprefix("r")
    if digits.isascii() and digits.isdecimal():
        try:
            return int(digits)
        except ValueError as exc:
            raise BbxError("cli", "INVALID_EXPECT_ROUND", str(exc), exit_code=2) from exc
    raise BbxError("cli", "INVALID_EXPECT_ROUND", f"Invalid --expect-round value: {raw!r}", exit_code=2)


def _positive_limit(raw: str | None, flag: str) -> int | None:
    if raw is None:
        return None
    try:
        attempts = int(raw)
        if attempts > 0:
            return attempts
    except ValueError:
        pass
    raise BbxError("cli", "INVALID_ARGUMENTS", f"{flag} requires a positive integer", exit_code=2)


def _deadline(raw: str | None) -> float | None:
    if raw is None:
        return None
    try:
        value = float(raw)
        if math.isfinite(value) and value > 0:
            return value
    except ValueError:
        pass
    raise BbxError("cli", "INVALID_ARGUMENTS", "--deadline-ts requires a positive finite timestamp", exit_code=2)


def _attempt_limit(rt: RuntimeContainer, args: Namespace, contract: BranchContract,
                   requested: int | None, default: int) -> int:
    limit = requested or min(default, contract.max_attempts or default)
    rt.occ.check_budget(contract, args.model, args.effort, limit)
    return limit


def _read_stdin_json(*, phase: str) -> Any:
    try:
        return load_json_strict(sys.stdin.read(), phase=phase)
    except (ValueError, RecursionError) as exc:
        raise BbxError(phase, "INVALID_JSON", f"Malformed JSON argument: {exc}", exit_code=2) from exc


def _read_json_file(path: Path, *, phase: str) -> Any:
    try:
        return load_json_strict(expand_host_path(path).read_text(encoding="utf-8"), phase=phase)
    except (OSError, ValueError, RecursionError) as exc:
        raise BbxError(phase, "INVALID_JSON_FILE", f"{path}: {exc}", exit_code=2) from exc


def _repo_head(repo: Path, *, phase: str) -> str:
    try:
        result = subprocess.run(
            ["git", "--no-replace-objects", "-C", str(repo), "rev-parse", "--verify", "HEAD^{commit}"],
            env=clean_git_env(),
            capture_output=True, text=True, check=True,
        )
    except (OSError, UnicodeError, subprocess.CalledProcessError) as exc:
        detail = exc.stderr.strip() if isinstance(exc, subprocess.CalledProcessError) and exc.stderr else str(exc)
        raise BbxError(phase, "REPO_HEAD_UNAVAILABLE", f"{repo}: {detail}", exit_code=2) from exc
    return parse_commit_oid(result.stdout.strip(), phase=phase)


def _write_exec_output(path: Path, content: str, *, phase: str = "exec") -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        parent_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            try:
                current = os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False)
            except FileNotFoundError:
                current = None
            if current is not None and not S_ISREG(current.st_mode):
                raise OSError("Output path must be a regular file")
            temp_name = f".bbx-out-{uuid4().hex}"
            temp_fd = os.open(
                temp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=parent_fd,
            )
            try:
                with os.fdopen(temp_fd, "w", encoding="utf-8") as stream:
                    stream.write(content)
                os.replace(temp_name, path.name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
            except BaseException:
                os.unlink(temp_name, dir_fd=parent_fd)
                raise
        finally:
            os.close(parent_fd)
    except OSError as exc:
        raise BbxError(phase, "OUTPUT_WRITE_FAILED", f"{path}: {exc}") from exc


def _emit(payload: Mapping[str, Any], profile: OutputProfile) -> None:
    frame = encode_cli_receipt(payload, profile)
    sys.stdout.write(frame.decode("utf-8"))
    sys.stdout.flush()


def _resolve_agy_session(raw: str | None) -> str | None:
    if raw is None:
        return None
    if isinstance(raw, str):
        try:
            if path := find_agy_session(raw):
                return str(path.resolve())
        except (OSError, ValueError, RuntimeError):
            pass
    raise BbxError("cli", "AGY_SESSION_NOT_FOUND", f"Missing AGY session directory: {raw!r}", exit_code=2)


def _session_from_plan(plan: str | None, explicit: str | None) -> str | None:
    session = _resolve_agy_session(explicit)
    if plan:
        brain = agy_brain_dir().resolve()
        path = Path(plan)
        if path.is_relative_to(brain) and len(path.relative_to(brain).parts) > 1:
            inferred = _resolve_agy_session(path.relative_to(brain).parts[0])
            if session and inferred != session:
                raise BbxError("cli", "AGY_SESSION_MISMATCH",
                               "The plan and --agy-session point to different sessions.", exit_code=2)
            return inferred
    return session


def _prepend_agy_session_guidance(instructions_text: str | None, agy_session_dir: str | None) -> str | None:
    if agy_session_dir is None:
        return instructions_text
    guidance = (
        f"Primary-source plan artifacts and scratch/ reports explicitly referenced under {agy_session_dir} "
        "are strictly read-only; never modify them or read .system_generated/logs/."
    )
    return f"{guidance}\n{instructions_text}" if instructions_text else guidance


def _source_file(raw: str | None, flag: str, phase: str) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise BbxError(phase, "INVALID_SOURCE_FILE", f"{flag} requires a file path.", exit_code=2)
    path = expand_host_path(raw).resolve()
    if not path.is_file():
        raise BbxError(phase, "SOURCE_FILE_NOT_FOUND", f"Missing {flag} file: {path}", exit_code=2)
    return str(path)


def _check_host_paths(rt: RuntimeContainer, phase: str, args: Mapping[str, Any]) -> None:
    if reason := rt.guard.validate_bbx_paths(phase, args, os.getcwd()):
        raise BbxError(phase, "HOST_PATH_DISALLOWED", reason, exit_code=2)


def _check_verifiers(rt: RuntimeContainer, phase: str, repo: Path, args: Mapping[str, Any]) -> None:
    for command in extract_mcp_verify_cmds(phase, args):
        if reason := rt.guard.validate_verify_command(command, str(repo)):
            raise BbxError(phase, "VERIFY_CMD_DISALLOWED", reason, exit_code=2)


def _handle_branch(rt: RuntimeContainer, args: Namespace) -> tuple[dict[str, Any], int]:
    _check_host_paths(rt, "branch", {"repo": str(args.repo), "plan": args.plan})
    _check_verifiers(rt, "branch", args.repo, {"gate": args.gate})
    plan = _source_file(args.plan, "--plan", "branch")
    if args.frozen_model is not None and not args.frozen_model.strip():
        raise BbxError("cli", "INVALID_ARGUMENTS", "--frozen-model cannot be blank", exit_code=2)
    contract = BranchContract(
        frozen_model=args.frozen_model.strip() if args.frozen_model else None,
        max_effort=args.max_effort,
        max_attempts=_positive_limit(args.max_attempts, "--max-attempts"),
        max_parallel=_positive_limit(args.max_parallel, "--max-parallel"),
        deadline_ts=_deadline(args.deadline_ts),
        plan=plan,
        goal=(args.goal or "").strip(),
        gate=args.gate,
        protect=tuple(args.protect or ()),
        agy_session_dir=_session_from_plan(plan, args.agy_session),
        base_ref=args.base if args.base is not None else BranchContract.base_ref,
    )
    snapshot = rt.occ.branch_configure(
        args.repo, args.branch, contract, reset=args.reset, base_specified=args.base is not None,
        coordinator=args.coordinator,
    )
    record_repo_registration(rt.ledger, args.repo)
    status = rt.occ.resolve_child_worktree(args.repo, args.branch)
    return {
        "ok": True, "branch": short_branch_name(snapshot.target_ref),
        "child_wt": str(status.child_wt) if status else None, **asdict(snapshot),
    }, 0


def _handle_delegate(rt: RuntimeContainer, args: Namespace) -> tuple[dict[str, Any], int]:
    _check_host_paths(rt, "delegate", {"repo": str(args.repo)})
    started = time.monotonic()
    if args.action == "open":
        _check_verifiers(rt, "delegate", args.repo, {"gate": args.gate})
        result = rt.occ.open_delegation(
            args.repo, branch=args.branch, deputy_id=args.deputy_id, allow=tuple(args.allow),
            goal=args.goal, gate=args.gate, read_pins=tuple(args.read_pins or ()),
            protect=tuple(args.protect or ()), max_effort=args.max_effort,
            max_attempts=_positive_limit(args.max_attempts, "--max-attempts"),
            max_parallel=_positive_limit(args.max_parallel, "--max-parallel"),
            deadline_ts=_deadline(args.deadline_ts),
        )
    elif args.action == "shrink":
        result = rt.occ.shrink_delegation(args.repo, branch=args.branch, allow=tuple(args.allow))
    elif args.action == "escalate":
        result = rt.occ.escalate_delegation(
            args.repo, branch=args.branch, reason=args.reason or "", confirm_stopped=rt.confirm_stopped,
        )
    elif args.action == "takeover":
        result = rt.occ.takeover_delegation(args.repo, branch=args.branch, draft_sha=args.draft_sha)
    elif args.action == "abort":
        result = rt.occ.abort_delegation(
            args.repo, branch=args.branch, reason=args.reason or "", confirm_stopped=rt.confirm_stopped,
        )
    else:
        raise BbxError("cli", "INVALID_ARGUMENTS", "Unknown delegation action", exit_code=2)
    record_repo_registration(rt.ledger, args.repo)
    receipt = {"ok": True, **result}
    code = 0 if receipt["ok"] else 1
    event_id = safe_append_event(rt.ledger, FactEventInput(
        component="worktree_occ", action=f"delegate_{args.action}", exit_code=code,
        workspace=str(args.repo), repo=str(args.repo), duration_ms=int((time.monotonic() - started) * 1000),
        is_anomaly=bool(code), anomaly_type="TOOL_EXEC_ERROR" if code else "NONE",
        correlation_id=result.get("delegation_id"),
    ))
    if event_id:
        receipt["preflight_event_id"] = event_id
    return receipt, code


def _submit_slices(args: Namespace) -> list[dict[str, Any]]:
    if args.slices is None and args.slices_file is None:
        if not (args.verify_cmd or "").strip():
            raise BbxError("cli", "INVALID_ARGUMENTS", "Single-slice submit requires --verify-cmd", exit_code=2)
        if not args.allow:
            raise BbxError("cli", "INVALID_ARGUMENTS", "Single-slice submit requires nonempty --allow", exit_code=2)
        return [{
            "slice_id": "s1",
            "scope": {"allowed": args.allow},
            "context_refs": args.context_refs or [],
            "read_pins": args.read_pins or [],
        }]
    if args.slices_file is not None:
        slices = _read_json_file(Path(args.slices_file), phase="submit")
    elif args.slices == "-":
        slices = _read_stdin_json(phase="submit")
    else:
        return args.slices
    if not isinstance(slices, list) or any(not isinstance(item, dict) for item in slices):
        raise BbxError("submit", "INVALID_SLICES", "Expected a JSON array of slices", exit_code=2)
    return slices


def _handle_submit(rt: RuntimeContainer, args: Namespace) -> tuple[dict[str, Any], int]:
    _check_host_paths(rt, "submit", {
        "repo": str(args.repo), "plan": args.plan, "prior_review": args.prior_review, "slices_file": args.slices_file,
    })
    plan = _source_file(args.plan, "--plan", "submit")
    prior = _source_file(args.prior_review, "--prior-review", "submit")
    agy_session_dir = _session_from_plan(plan, args.agy_session)
    batch_protect = args.protect or []
    slices = _submit_slices(args)
    if slices:
        _check_host_paths(rt, "submit", {"slices": slices, "protect": batch_protect})
    _check_verifiers(rt, "submit", args.repo, {"verify_cmd": args.verify_cmd, "slices": slices})
    for item in slices:
        spec = item.get("spec", item)
        if not isinstance(spec, dict):
            continue
        scope = spec.get("scope", {})
        protected = scope.get("protected", []) if isinstance(scope, dict) else None
        if not isinstance(protected, list) or any(not isinstance(glob, str) for glob in protected):
            raise BbxError("spec", "BAD_SLICE_SPEC", "Expected a scope with a protected path array")
        spec["scope"] = {**scope, "protected": list(dict.fromkeys([*protected, *batch_protect]))}
        for key, value in (("plan", plan), ("prior_review", prior)):
            if raw := spec.get(key):
                spec[key] = _source_file(raw, "--" + key.replace("_", "-"), "submit")
            elif value is not None:
                spec[key] = value
        if args.intent is not None:
            spec.setdefault("intent", args.intent)
        if spec.get("agy_session_dir") or spec.get("plan"):
            session = _session_from_plan(spec.get("plan"), spec.get("agy_session_dir") or agy_session_dir)
            if session:
                spec["agy_session_dir"] = session
        command = spec.get("verify_cmd")
        if not args.verify_cmd and (command is None or isinstance(command, str) and not command.strip()):
            _check_verifiers(rt, "submit", args.repo, {"verify_cmd": ""})
    requested = _positive_limit(args.max_attempts, "--max-attempts")
    started = time.monotonic()
    result = rt.occ.submit(
        args.repo, branch=args.branch, request_id=args.request_id, slices=slices,
        run_id=args.run_id, model=args.model, effort=args.effort, max_attempts=requested,
        default_verify_cmd=args.verify_cmd, agy_session_dir=agy_session_dir,
    )
    warning = launch_jobs(rt, args.repo, result)
    payload = asdict(result)
    if isinstance(warning, str) and warning:
        payload["job_host_diag_warning"] = warning
    return _lease_receipt(rt, args, payload, started)


def _handle_wait(rt: RuntimeContainer, args: Namespace) -> tuple[dict[str, Any], int]:
    _check_host_paths(rt, "wait", {"repo": str(args.repo)})
    try:
        timeout = float(args.timeout_sec) if args.timeout_sec is not None else DEFAULT_WAIT_TIMEOUT_SEC
    except ValueError:
        timeout = -1
    materialization_sec = 30
    limit = MCP_CALL_TIMEOUT_SEC - VERIFY_TIMEOUT_SEC - materialization_sec - MCP_SHUTDOWN_GRACE_SEC
    if not 0 <= timeout < limit:
        raise BbxError("cli", "INVALID_ARGUMENTS", f"--timeout-sec must be in [0, {limit})", exit_code=2)
    started = time.monotonic()
    result = rt.occ.wait_any(
        args.repo, branch=args.branch, lease_ids=tuple(args.lease_ids or ()), timeout_sec=timeout,
    )
    return _lease_receipt(rt, args, result, started)


def _handle_abort(rt: RuntimeContainer, args: Namespace) -> tuple[dict[str, Any], int]:
    _check_host_paths(rt, "abort", {"repo": str(args.repo)})
    started = time.monotonic()
    result = rt.occ.abort_lease(
        args.repo, branch=args.branch, lease_id=args.lease_id, reason=args.reason,
        confirm_stopped=rt.confirm_stopped,
    )
    return _lease_receipt(rt, args, result, started)


def _lease_receipt(
    rt: RuntimeContainer, args: Namespace, result: Mapping[str, Any], started: float,
) -> tuple[dict[str, Any], int]:
    receipt = {"ok": True, **result}
    code = 0 if receipt["ok"] else 1
    index_warning = result.get("lease_index_warning")
    diag_warning = result.get("job_host_diag_warning")
    warning = " ".join(filter(None, (index_warning, diag_warning)))
    anomaly = "TOOL_EXEC_ERROR" if code or diag_warning else "LEASE_INDEX_WARNING" if index_warning else "NONE"
    event_id = safe_append_event(rt.ledger, FactEventInput(
        component="worktree_occ", action=args.command, exit_code=code,
        workspace=str(args.repo), repo=str(args.repo), duration_ms=int((time.monotonic() - started) * 1000),
        is_anomaly=bool(code or warning), anomaly_type=anomaly, raw_diag=warning,
        correlation_id=getattr(args, "request_id", None) or getattr(args, "lease_id", None),
    ))
    if event_id:
        receipt["preflight_event_id"] = event_id
    return receipt, code


def _exec_policy(effort: str | None, model: str | None = None) -> RoleTurnPolicy:
    try:
        return resolve_role_turn_policy("exec", model=model, effort=effort)
    except ValueError as exc:
        raise BbxError("cli", "INVALID_ARGUMENTS", str(exc), exit_code=2) from exc


def _handle_review(rt: RuntimeContainer, args: Namespace) -> tuple[dict[str, Any], int]:
    request = ReviewRequest(
        repo=args.repo, branch=args.branch, gate=args.gate, plan=args.plan,
        prior_review=args.prior_review, focus=args.focus, protect=tuple(args.protect or ()),
        out=Path(args.out) if args.out is not None else None, agy_session=args.agy_session,
        model=args.model, effort=args.effort, multi_agent=args.multi_agent,
    )
    with review_branch(args.branch):
        outcome = rt.review.run_review(request)
    receipt = outcome.to_dict()
    if receipt.get("reason") == "REVIEW_GATE_FAILED":
        event_id = safe_append_event(rt.ledger, FactEventInput(
            component="bbx_cli", action="verify_failed", exit_code=outcome.exit_code,
            is_anomaly=True, anomaly_type="VERIFY_CMD_FAILED",
            repo=str(request.repo), workspace=str(request.repo), raw_diag=receipt["reason"],
            metrics={"instance_id": receipt["instance_id"], "gate_reason": receipt["gate_result"]["reason"]},
        ))
        if event_id:
            receipt["preflight_event_id"] = event_id
    return receipt, outcome.exit_code


def _handle_run(rt: RuntimeContainer, args: Namespace) -> tuple[dict[str, Any], int]:
    expect_round = _parse_expect_round(args.expect_round)
    requested = _positive_limit(args.max_attempts, "--max-attempts")
    run = rt.occ.status(args.repo, args.run_id)["run"]
    attempts = _attempt_limit(rt, args, BranchContract(**run["branch_contract"]), requested, DEFAULT_SLICE_MAX_ATTEMPTS)
    res = dict(
        rt.occ.run_slice(
            args.repo,
            args.run_id,
            args.slice_id,
            model=args.model,
            effort=args.effort,
            auto_stage=bool(args.auto_stage),
            continue_turn=bool(args.continue_turn),
            note=args.note or "",
            findings=args.findings,
            expect_round=expect_round,
            max_attempts=attempts,
            fresh_session=bool(args.fresh_session),
            rebase_target=bool(args.rebase_target),
        )
    )
    record_worker_audit(rt.ledger, args.repo, res)
    ok = bool(res.get("ok", False))
    turn = res.get("turn") if isinstance(res.get("turn"), Mapping) else {}
    # Deduplicate PostToolUse only when the CLI outcome matches the worker turn outcome;
    # if worker succeeded (turn.ok) and downstream verify_cmd/stage failed (not ok), keep PostToolUse distinct.
    if turn.get("preflight_event_id") and "preflight_event_id" not in res and (ok == bool(turn.get("ok"))):
        res["preflight_event_id"] = turn["preflight_event_id"]
    return {"ok": ok, **res}, (0 if ok else 1)


def _handle_reverify(rt: RuntimeContainer, args: Namespace) -> tuple[dict[str, Any], int]:
    expect_round = _parse_expect_round(args.expect_round)
    res = dict(
        rt.occ.reverify_slice(
            args.repo,
            args.run_id,
            args.slice_id,
            auto_stage=bool(args.auto_stage),
            expect_round=expect_round,
            note=args.note or "",
        )
    )
    ok = bool(res.get("ok", False))
    return {"ok": ok, **res}, (0 if ok else 1)


def _handle_update_spec(rt: RuntimeContainer, args: Namespace) -> tuple[dict[str, Any], int]:
    patch = args.patch
    if patch == "-":
        patch = _read_stdin_json(phase="update-spec")
        if error := validate_bbx_decoded_options("update-spec", {"--patch": patch}):
            raise BbxError("cli", "INVALID_ARGUMENTS", error, exit_code=2)
    _check_host_paths(rt, "update-spec", {"repo": str(args.repo), "patch": patch})
    _check_verifiers(rt, "update-spec", args.repo, {"patch": patch})
    for key in ("plan", "prior_review"):
        if isinstance(raw := patch.get(key), str) and raw:
            patch[key] = _source_file(raw, "--" + key.replace("_", "-"), "update-spec")
    if isinstance(session := patch.get("agy_session_dir"), str) and session:
        patch["agy_session_dir"] = _resolve_agy_session(session)
    res = dict(rt.occ.update_spec(args.repo, args.run_id, args.slice_id, patch=patch))
    return {"ok": True, **res}, 0


def _handle_recast(rt: RuntimeContainer, args: Namespace) -> tuple[dict[str, Any], int]:
    res = dict(rt.occ.recast_slice(args.repo, args.run_id, args.slice_id, reason=args.reason or ""))
    return {"ok": True, **res}, 0


def _handle_land_batch(rt: RuntimeContainer, args: Namespace) -> tuple[dict[str, Any], int]:
    started = time.monotonic()
    res = dict(rt.occ.land_batch(args.repo, args.run_id, handoff=bool(args.handoff)))
    evt_id = safe_append_event(
        rt.ledger,
        FactEventInput(
            component="worktree_occ",
            action="land_batch",
            exit_code=0,
            workspace=str(args.repo),
            repo=str(args.repo),
            duration_ms=int((time.monotonic() - started) * 1000),
        ),
    )
    if evt_id:
        res["preflight_event_id"] = evt_id
    return {"ok": True, **res}, 0


def _merge_payload(receipt: MergeReceipt) -> dict[str, Any]:
    # asdict cannot deepcopy the immutable nested disposition maps.
    return {field.name: value for field in fields(receipt) if (value := getattr(receipt, field.name)) is not None}


def _handle_merge_main(rt: RuntimeContainer, args: Namespace) -> tuple[dict[str, Any], int]:
    started = time.monotonic()
    res = _merge_payload(rt.merge_main(
        args.repo, args.branch, args.verified_sha, cleanup=bool(args.cleanup), confirm=confirm_merge,
    ))
    key = merge_receipt_key(args.repo, args.branch, args.verified_sha)
    evt_id = safe_append_event(
        rt.ledger,
        FactEventInput(
            component="worktree_occ",
            action="merge_main",
            exit_code=0,
            workspace=str(args.repo),
            repo=str(args.repo),
            duration_ms=int((time.monotonic() - started) * 1000),
            idempotency_key=key,
            merge_telemetry={
                "verified_sha": args.verified_sha,
                "branch": args.branch,
            },
        ),
    )
    if evt_id:
        res["preflight_event_id"] = evt_id
    return {"ok": True, **res}, 0


def _handle_merge_branch(rt: RuntimeContainer, args: Namespace) -> tuple[dict[str, Any], int]:
    started = time.monotonic()
    receipt = rt.occ.merge_branch(args.repo, args.branch, args.verified_sha, cleanup=bool(args.cleanup))
    res = _merge_payload(receipt)
    if receipt.merged_child is not None:
        res["parent_after"] = receipt.merged_child.parent_after
    evt_id = safe_append_event(
        rt.ledger,
        FactEventInput(
            component="worktree_occ",
            action="merge_branch",
            exit_code=0,
            workspace=str(args.repo),
            repo=str(args.repo),
            duration_ms=int((time.monotonic() - started) * 1000),
        ),
    )
    if evt_id:
        res["preflight_event_id"] = evt_id
    return {"ok": True, **res}, 0


def _read_prompt_file(raw, flag, phase):
    path = expand_host_path(raw)
    if not path.is_file():
        raise BbxError(phase, f"{flag.upper()}_NOT_FOUND", f"Missing --{flag} file: {path}", exit_code=2)
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise BbxError(phase, "INVALID_ARGUMENTS", f"--{flag} must be UTF-8: {path}", exit_code=2) from exc


def _prompt(args):
    if args.prompt_text is None:
        return _read_prompt_file(args.prompt, "prompt", args.command)
    return sys.stdin.read() if args.prompt_text == "-" else args.prompt_text


def _handle_consult(rt: RuntimeContainer, args: Namespace) -> tuple[dict[str, Any], int]:
    _check_host_paths(rt, "consult", {"repo": str(args.repo), "prompt": args.prompt})
    policy = _exec_policy(args.effort)
    request = TurnRequest(
        cwd=str(args.repo), repo=str(args.repo), prompt=_prompt(args), sandbox="readonly", role="exec",
        model=policy.model, effort=policy.effort, instructions=None, output_schema=None, session_id=None,
        multi_agent=bool(args.multi_agent),
    )
    started = time.monotonic()
    head = _repo_head(args.repo, phase=args.command)
    turn = rt.runner.run_turn(request)
    return _finish_turn(rt, args, turn, started, "readonly", head)


def _archive_consult(payload: dict[str, Any], text: str) -> None:
    size = len(text.encode("utf-8"))
    payload.update(raw_text=clip_utf8(text, CONSULT_INLINE_TEXT_BYTES),
                   raw_text_truncated=size > CONSULT_INLINE_TEXT_BYTES)
    if payload["ok"] or text:
        date = time.strftime("%Y%m%d", time.gmtime())
        suffix = ".md" if payload["ok"] else ".md.partial"
        path = resolve_cache_dir(CONSULT_ARCHIVE_DIR) / f"consult_{date}_{uuid4().hex}{suffix}"
        _write_exec_output(path, text, phase="consult")
        payload["out" if payload["ok"] else "partial_out"] = str(path)
        if not payload["ok"]:
            payload["partial_output_bytes"] = size


def _handle_exec(rt: RuntimeContainer, args: Namespace) -> tuple[dict[str, Any], int]:
    policy = _exec_policy(args.effort, args.model)
    _check_host_paths(rt, "exec", {
        "repo": str(args.repo), "prompt": args.prompt, "instructions": args.instructions,
        "schema": args.schema, "out": args.out,
    })
    prompt_text = _prompt(args)
    agy_session_dir = _resolve_agy_session(args.agy_session)
    instructions_text: str | None = None
    if args.instructions:
        instructions_text = _read_prompt_file(args.instructions, "instructions", "exec")
    instructions_text = _prepend_agy_session_guidance(instructions_text, agy_session_dir)
    schema_obj: Mapping[str, Any] | None = None
    if args.schema:
        loaded = _read_json_file(Path(args.schema), phase="exec")
        if not isinstance(loaded, Mapping):
            raise BbxError("exec", "INVALID_SCHEMA", "--schema must contain a JSON object", exit_code=2)
        schema_obj = loaded

    sandbox_mode = args.sandbox or "readonly"
    started = time.monotonic()
    checkout = rt.occ.create_cow_sandbox(args.repo) if sandbox_mode == "cow" else nullcontext(args.repo)
    with checkout as handle:
        audit_repo = handle.checkout if sandbox_mode == "cow" else handle
        try:
            repo_head_sha = _repo_head(audit_repo, phase=args.command)
            request = TurnRequest(
                cwd=str(audit_repo),
                repo=str(args.repo),
                prompt=prompt_text,
                sandbox=sandbox_mode,
                role="exec",
                model=policy.model,
                effort=policy.effort,
                instructions=instructions_text,
                output_schema=schema_obj,
                session_id=args.session,
                multi_agent=bool(args.multi_agent),
            )
        except BaseException:
            if sandbox_mode == "cow":
                handle.mark_stopped()
            raise
        turn = rt.runner.run_turn(request)
        if sandbox_mode == "cow" and turn.can_release_checkout:
            handle.mark_stopped()
    return _finish_turn(rt, args, turn, started, sandbox_mode, repo_head_sha)


def _save_exec_output(rt: RuntimeContainer, args: Namespace, payload: dict[str, Any], text: str) -> None:
    if not payload["ok"]:
        payload["partial_out"] = None
    if not args.out or not (payload["ok"] or text):
        return
    _check_host_paths(rt, "exec", {"out": args.out})
    partial_path = expand_host_path(f"{args.out}.partial")
    if not payload["ok"]:
        _write_exec_output(partial_path, text)
        payload["partial_out"] = str(partial_path)
        payload["partial_output_bytes"] = len(text.encode("utf-8"))
        return
    out_path = expand_host_path(args.out)
    _write_exec_output(out_path, text)
    payload["out"] = str(out_path)
    try:
        partial_path.unlink(missing_ok=True)
    except OSError as exc:
        raise BbxError("exec", "PARTIAL_CLEANUP_FAILED", f"{partial_path}: {exc}") from exc


def _finish_turn(rt, args, turn, started, sandbox_mode, head):
    branch = "consult" if args.command == "consult" else f"exec:{sandbox_mode}"
    event = record_codex_turn_event(rt.ledger, args.repo, turn, started, branch=branch)
    failure = None
    drifted = False
    if sandbox_mode == "readonly":
        try:
            drifted = _repo_head(args.repo, phase=args.command) != head
        except BbxError as exc:
            failure = exc
    payload = _turn_receipt(turn, event, sandbox_mode, head, drifted)
    if failure is not None:
        payload.update(ok=False, repo_head_sha=None)
    text = turn.raw_text or turn.summary
    try:
        if args.command == "consult":
            _archive_consult(payload, text)
        else:
            payload.update(summary=turn.summary, raw_text=turn.raw_text)
            _save_exec_output(rt, args, payload, text)
    except BbxError as exc:
        if failure is None:
            failure = exc
        else:
            payload["output_error"] = exc.to_payload()
    if failure is not None:
        # The successful turn event must not deduplicate a downstream CLI failure.
        payload.pop("preflight_event_id")
        payload.update(ok=False, exit_code=failure.exit_code)
        failure.details.update(payload)
        raise failure
    return payload, (0 if turn.ok else (turn.exit_code or 1))


def _turn_receipt(turn, evt_id, sandbox_mode, repo_head_sha, head_drifted):
    payload: dict[str, Any] = {
        "ok": turn.ok,
        "exit_code": turn.exit_code,
        "sandbox": sandbox_mode,
        "repo_head_sha": None if head_drifted else repo_head_sha,
        "session_id": turn.session_id,
        "reason": turn.reason,
        "detail": turn.detail,
        "metrics": dict(turn.metrics),
        "preflight_event_id": turn.preflight_event_id or evt_id or None,
        "out": None,
    }
    if not turn.ok:
        for key in ("partial_output_bytes", "idle_for_sec"):
            if key in turn.metrics:
                payload[key] = turn.metrics[key]
    if head_drifted:
        payload["head_drifted"] = True
    return payload


def _handle_lead(rt: RuntimeContainer, args: Namespace) -> tuple[dict[str, Any], int]:
    _check_host_paths(rt, "lead", {"repo": str(args.repo)})
    with ExitStack() as writer:
        writer.enter_context(occ_writer(rt.config_dir))
        snapshot = rt.occ.active_branch(args.repo, args.branch)
        reply = rt.relay.dispatch(args.lead_repo, snapshot, args.tier, conversation=args.conversation,
                                  action=args.action, on_bound=writer.close)
    branch = short_branch_name(snapshot.target_ref)
    metadata = {
        "branch": branch, "instance_id": snapshot.instance_id, "contract_version": snapshot.contract_version,
        "conversation": reply.conversation, "recipient": reply.recipient, "tier": args.tier,
        "relay_usage": dict(reply.usage), "relay_duration_ms": reply.duration_ms,
    }
    report = loads_strict(reply.report_json)
    details = {**metadata, "report": report}
    if report.get("error"):
        raise BbxError("lead", "LEAD_BLOCKED", str(report["error"]), details=details)
    if report.get("branch") != branch:
        raise BbxError("lead", "LEAD_BRANCH_MISMATCH", branch, details=metadata)
    sha = report.get("verified_sha")
    trunk = snapshot.contract.base_ref == MAIN_REF
    if not isinstance(sha, str) or not sha:
        raise BbxError("lead", "LEAD_NOT_VERIFIED", branch, details=details)
    if trunk and (report.get("review_verdict") != "PASS" or report.get("intent_aligned") is not True
                  or sha != report.get("reviewed_sha")):
        raise BbxError("lead", "LEAD_NOT_VERIFIED", branch, details=details)
    if report.get("base_ref") != snapshot.contract.base_ref:
        raise BbxError("lead", "LEAD_BASE_MISMATCH", branch, details=metadata)
    try:
        review = rt.occ.verified_delivery(args.repo, snapshot, sha)
    except BbxError as exc:
        exc.details.update(metadata)
        raise
    if not trunk:
        return {"ok": True, **details, "verified_sha": sha}, 0
    if review is None:
        raise BbxError("lead", "LEAD_NOT_VERIFIED", branch, details=details)
    if review.base_ref != snapshot.contract.base_ref or report.get("base_sha") != review.main_base_sha:
        raise BbxError("lead", "LEAD_BASE_MISMATCH", branch, details=metadata)
    return {"ok": True, **details, "verified_sha": review.reviewed_sha, "review": asdict(review)}, 0


def _public_pool(pool: PoolLiveSnapshot) -> dict[str, Any]:
    # Global status cannot establish ownership of repository sessions.
    turns = tuple({**row, "session_id": None} if isinstance(row, Mapping) and "repo" in row else row
                  for row in pool.live_turns)
    public = replace(pool, live_turns=turns).to_public()
    return {**asdict(public), "reachable": pool.reachable}


def _handle_status(rt: RuntimeContainer, args: Namespace) -> tuple[dict[str, Any], int]:
    payload: dict[str, Any] = {"ok": True, "contract_version": CLI_CONTRACT_VERSION}
    if args.probe or args.stats:
        snap = rt.runner.probe()
        payload.update(asdict(replace(snap, pool=None)))
        if snap.pool is not None:
            payload["pool"] = _public_pool(snap.pool)
        if args.stats:
            payload["ledger_stats"] = asdict(rt.ledger.summarize_recent())
        return payload, (0 if snap.ok else 1)
    if args.repo is not None:
        payload.update(rt.occ.status(args.repo, args.run_id, args.slice_id))
    if args.pool or args.repo is None:
        payload["pool"] = _public_pool(rt.runner.read_pool_live_status())
    return payload, 0


def _handle_gc(rt: RuntimeContainer, args: Namespace) -> tuple[dict[str, Any], int]:
    res = rt.collect_garbage(args.repo, apply=bool(args.apply))
    return {"ok": True, **res}, 0


_HANDLERS = {
    "branch": _handle_branch,
    "delegate": _handle_delegate,
    "lead": _handle_lead,
    "submit": _handle_submit,
    "wait": _handle_wait,
    "abort": _handle_abort,
    "review": _handle_review,
    "run": _handle_run,
    "reverify": _handle_reverify,
    "update-spec": _handle_update_spec,
    "recast": _handle_recast,
    "land-batch": _handle_land_batch,
    "merge-main": _handle_merge_main,
    "merge-branch": _handle_merge_branch,
    "exec": _handle_exec,
    "consult": _handle_consult,
    "status": _handle_status,
    "gc": _handle_gc,
}


@contextmanager
def _cancel_on_term(command):
    if command not in ("exec", "consult", "review", "run", "lead") or threading.current_thread() is not threading.main_thread():
        yield
        return
    cancelled = False

    def cancel(signum, frame):
        nonlocal cancelled
        if cancelled:
            return
        cancelled = True
        if command == "lead":
            # Unwind through relay cleanup while the binding locks are held.
            raise SystemExit(128 + signum)

    previous = signal.signal(signal.SIGTERM, cancel)
    token = turn_cancel_check.set(lambda: cancelled)
    try:
        yield
    finally:
        turn_cancel_check.reset(token)
        signal.signal(signal.SIGTERM, previous)


def main(argv: Sequence[str] | None = None, *, container: RuntimeContainer | None = None) -> int:
    parser = build_bbx_parser(
        _JsonArgumentParser,
        _HANDLERS,
        description="Headless BBX V10 sandboxed worker & OCC runtime",
        resolve_repo=False,
    )
    profile: OutputProfile = "cli"
    rt = container
    args = None
    try:
        profile = consume_output_profile()
        parsed = parser.parse_args(argv)
        try:
            args = decode_bbx_namespace(parsed)
        except ValueError as exc:
            if isinstance(exc.__cause__, BbxError):
                raise exc.__cause__
            raise BbxError("cli", "INVALID_ARGUMENTS", str(exc), exit_code=2) from exc
        rt = container if container is not None else build_runtime()
        skip_writer = args.command in ("status", "exec", "consult", "lead") or (args.command == "gc" and not args.apply)
        with nullcontext() if skip_writer else occ_writer(rt.config_dir):
            with _cancel_on_term(args.command):
                payload, code = args.handler(rt, args)
    except BbxError as exc:
        payload, code = exc.to_payload(), exc.exit_code or 1
        invalid_input = exc.code in {
            "INVALID_SLICES", "INVALID_SLICE", "DUPLICATE_SLICE", "AMBIGUOUS_SPEC",
            "BAD_SLICE_ID", "BAD_RUN_ID", "BAD_BRANCH", "BAD_CHILD_BRANCH", "MAIN_BRANCH_DENY",
            "BAD_BASE_BRANCH", "BAD_BRANCH_CONTRACT", "BAD_COMMIT_OID",
        }
        if args is None or invalid_input or exc.exit_code == 2 or exc.phase in ("budget", "spec", "cli"):
            event_id = record_rejection(exc.code, ledger=rt.ledger if rt else None, exit_code=code,
                                        repo=str(getattr(args, "repo", "") or ""), budget=exc.phase == "budget")
            if event_id:
                payload["preflight_event_id"] = event_id
    except Exception as exc:
        payload = {"ok": False, "phase": "internal", "code": "UNHANDLED_ERROR", "error": str(exc)}
        code = 1
    try:
        _emit(payload, profile)
    except BrokenPipeError:
        with suppress(OSError), open(os.devnull, "wb") as sink:
            os.dup2(sink.fileno(), sys.stdout.fileno())
        return 141
    return code


if __name__ == "__main__":
    raise SystemExit(main())
