#!/usr/bin/env python3
"""Headless BBX V10 CLI router assembled exclusively from contract ports."""

from __future__ import annotations

from argparse import ArgumentParser, Namespace
from contextlib import nullcontext
from dataclasses import asdict
from hashlib import sha256
import json
import math
import os
from pathlib import Path
from stat import S_ISREG
import subprocess
import sys
import time
from typing import Any, Mapping, Sequence
from uuid import uuid4

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from assembly.confirmation import confirm_merge
from assembly.container import (
    TURN_BUDGET_REJECTIONS, RuntimeContainer, agy_brain_dir, build_runtime, find_agy_session, merge_receipt_key,
    record_codex_turn_event, record_rejection, safe_append_event,
)
from contracts.cli_contract import (
    CLI_CONTRACT_VERSION, build_bbx_parser, decode_bbx_namespace, extract_mcp_verify_cmds, validate_bbx_decoded_options,
)
from contracts.ledger_contract import FactEventInput
from contracts.model_policy import RoleTurnPolicy, resolve_role_turn_policy
from contracts.runner_contract import TurnRequest
from contracts.worktree_contract import (
    BranchContract, DEFAULT_BATCH_MAX_ATTEMPTS, DEFAULT_SLICE_MAX_ATTEMPTS,
)
from vocab import BbxError, parse_commit_oid


class _JsonArgumentParser(ArgumentParser):
    def error(self, message: str) -> None:
        raise BbxError("cli", "INVALID_ARGUMENTS", message, exit_code=2)


def _parse_expect_round(raw: str | None) -> int | None:
    if raw is None or raw == "":
        return None
    cleaned = raw.strip()
    if cleaned.startswith("r") and cleaned[1:].isdigit():
        return int(cleaned[1:])
    if cleaned.isdigit():
        return int(cleaned)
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
        return json.load(sys.stdin)
    except (ValueError, RecursionError) as exc:
        raise BbxError(phase, "INVALID_JSON", f"Malformed JSON argument: {exc}", exit_code=2) from exc


def _read_json_file(path: Path, *, phase: str) -> Any:
    try:
        return json.loads(path.expanduser().read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError) as exc:
        raise BbxError(phase, "INVALID_JSON_FILE", f"{path}: {exc}", exit_code=2) from exc


def _repo_head(repo: Path) -> str:
    try:
        result = subprocess.run(
            ["git", "--no-replace-objects", "-C", str(repo), "rev-parse", "--verify", "HEAD^{commit}"],
            env={key: value for key, value in os.environ.items() if not key.startswith("GIT_")},
            capture_output=True, text=True, check=True,
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        detail = exc.stderr.strip() if isinstance(exc, subprocess.CalledProcessError) else str(exc)
        raise BbxError("exec", "REPO_HEAD_UNAVAILABLE", f"{repo}: {detail}", exit_code=2) from exc
    return parse_commit_oid(result.stdout.strip(), phase="exec")


def _write_exec_output(path: Path, content: str) -> None:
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
        raise BbxError("exec", "OUTPUT_WRITE_FAILED", f"{path}: {exc}") from exc


def _emit(payload: Mapping[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()


_WORK_METRICS = (
    "batch_wall_ms", "critical_path_ms", "parallel_speedup_ratio", "coordinator_wakeups",
    "auto_healed_slices", "loop_breakers_tripped",
)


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
        f"AGY session context is in {agy_session_dir} (primary-source plan artifacts, scratch/ reports, "
        "and ~/.gemini/antigravity/brain/ files are strictly read-only; never modify them)."
    )
    return f"{guidance}\n{instructions_text}" if instructions_text else guidance


def _source_file(raw: str | None, flag: str, phase: str) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise BbxError(phase, "INVALID_SOURCE_FILE", f"{flag} requires a file path.", exit_code=2)
    path = Path(raw).expanduser().resolve()
    if not path.is_file():
        raise BbxError(phase, "SOURCE_FILE_NOT_FOUND", f"Missing {flag} file: {path}", exit_code=2)
    return str(path)


def _plan_sha256(plan: str | None) -> str | None:
    if plan is None:
        return None
    try:
        return sha256(Path(plan).read_bytes()).hexdigest()
    except OSError:
        return None


def _check_host_paths(
    rt: RuntimeContainer, phase: str, args: Mapping[str, Any], *, child_wt: Path | None = None,
    review_archive: bool = False,
) -> None:
    if reason := rt.guard.validate_bbx_paths(phase, args, os.getcwd(), child_wt=child_wt, review_archive=review_archive):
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
    status = rt.occ.resolve_child_worktree(args.repo, args.branch)
    return {
        "ok": True, "branch": snapshot.target_ref.removeprefix("refs/heads/"),
        "child_wt": str(status.child_wt) if status else None, **asdict(snapshot),
    }, 0


def _work_slices(args: Namespace) -> list[dict[str, Any]]:
    if args.slices is None and args.slices_file is None:
        if not (args.verify_cmd or "").strip():
            raise BbxError("cli", "INVALID_ARGUMENTS", "Single-slice work requires --verify-cmd", exit_code=2)
        return [{
            "slice_id": "s1",
            "scope": {
                "allowed": args.allow if args.allow is not None else ["**"],
            },
            "context_refs": args.context_refs or [],
        }]
    if args.slices_file is not None:
        slices = _read_json_file(Path(args.slices_file), phase="work")
    elif args.slices == "-":
        slices = _read_stdin_json(phase="work")
    else:
        return args.slices
    if not isinstance(slices, list) or any(not isinstance(item, dict) for item in slices):
        raise BbxError("work", "INVALID_SLICES", "Expected a JSON array of slices", exit_code=2)
    return slices


def _handle_work(rt: RuntimeContainer, args: Namespace) -> tuple[dict[str, Any], int]:
    _check_host_paths(rt, "work", {
        "repo": str(args.repo), "plan": args.plan, "prior_review": args.prior_review, "slices_file": args.slices_file,
    })
    plan = _source_file(args.plan, "--plan", "work")
    prior = _source_file(args.prior_review, "--prior-review", "work")
    agy_session_dir = _session_from_plan(plan, args.agy_session)
    batch_protect = args.protect or []
    slices = _work_slices(args)
    _check_verifiers(rt, "work", args.repo, {"verify_cmd": args.verify_cmd, "slices": slices})
    frozen_run = {}
    if args.run_id is not None:
        try:
            frozen_run = rt.occ.status(args.repo, args.run_id)["run"]
        except BbxError as exc:
            if exc.code != "RUN_NOT_FOUND":
                raise
    requested_goal = frozen_run.get("requested_goal", frozen_run.get("goal"))
    frozen_manifest = frozen_run.get("manifest", {})
    for item in slices:
        spec = item.get("spec", item)
        if not isinstance(spec, dict):
            continue
        scope = spec.get("scope", {})
        protected = scope.get("protected", []) if isinstance(scope, dict) else None
        if not isinstance(protected, list) or any(not isinstance(glob, str) for glob in protected):
            raise BbxError("spec", "BAD_SLICE_SPEC", "Expected a scope with a protected path array")
        spec["scope"] = {**scope, "protected": list(dict.fromkeys([*protected, *batch_protect]))}
        _check_host_paths(rt, "work", {key: spec.get(key) for key in ("plan", "prior_review")})
        for key, value in (("plan", plan), ("prior_review", prior)):
            if raw := spec.get(key):
                spec[key] = _source_file(raw, "--" + key.replace("_", "-"), "work")
            elif value is not None:
                spec[key] = value
        if args.intent is not None:
            spec.setdefault("intent", args.intent)
        slice_id = item.get("slice_id")
        if requested_goal and isinstance(slice_id, str) and not (spec.get("plan") or spec.get("intent")):
            # Restore the slice default recorded by work --goal.
            frozen_spec = frozen_manifest.get(slice_id, {})
            if frozen_spec.get("goal") == requested_goal.strip():
                spec.setdefault("goal", requested_goal)
        if spec.get("agy_session_dir") or spec.get("plan"):
            session = _session_from_plan(spec.get("plan"), spec.get("agy_session_dir") or agy_session_dir)
            if session:
                spec["agy_session_dir"] = session
        command = spec.get("verify_cmd")
        if not args.verify_cmd and (command is None or isinstance(command, str) and not command.strip()):
            _check_verifiers(rt, "work", args.repo, {"verify_cmd": ""})
    first = slices[0] if slices else {}
    first_spec = first.get("spec", first)
    first_intent = first_spec.get("intent") if isinstance(first_spec, Mapping) else None
    goal = requested_goal if requested_goal is not None else first_intent or args.branch
    requested = _positive_limit(args.max_attempts, "--max-attempts")
    if frozen_run:
        contract = BranchContract(**frozen_run["branch_contract"])
    else:
        try:
            contract = rt.occ.active_branch(args.repo, args.branch).contract
        except BbxError as exc:
            if exc.code != "CHILD_WORKTREE_REQUIRED":
                raise
            contract = BranchContract()
    attempts = _attempt_limit(rt, args, contract, requested, DEFAULT_BATCH_MAX_ATTEMPTS)
    res = dict(rt.occ.work(
        args.repo, branch=args.branch, goal=goal, slices=slices,
        run_id=args.run_id, model=args.model, effort=args.effort,
        max_attempts=attempts,
        default_verify_cmd=args.verify_cmd, agy_session_dir=agy_session_dir,
    ))
    ok = bool(res.get("ok"))
    exit_code = 0 if ok else 1
    anomaly = "NONE" if ok else "VERIFY_CMD_FAILED"
    for row in res["results"]:
        # OCC returns pre-dispatch errors as rows. Worker turns already have a finish event.
        phase = row.get("phase")
        if "turn" not in row and phase in ("budget", "spec"):
            record_rejection(row["code"], ledger=rt.ledger, repo=str(args.repo), exit_code=exit_code,
                             budget=phase == "budget")
        if phase == "budget" or row.get("reason") in TURN_BUDGET_REJECTIONS:
            anomaly = "BUDGET_REJECTED"
        elif phase == "spec" and anomaly == "VERIFY_CMD_FAILED":
            anomaly = "TOOL_EXEC_ERROR"
    evt_id = safe_append_event(
        rt.ledger,
        FactEventInput(
            component="worktree_occ",
            action="work",
            exit_code=exit_code,
            is_anomaly=not ok,
            anomaly_type=anomaly,
            workspace=str(args.repo),
            repo=str(args.repo),
            duration_ms=int(res.get("batch_wall_ms", 0)),
            metrics={key: res[key] for key in _WORK_METRICS if key in res} or None,
        ),
    )
    if evt_id:
        res["preflight_event_id"] = evt_id
    return res, exit_code


def _turn_policy(role: str, args: Namespace) -> RoleTurnPolicy:
    try:
        return resolve_role_turn_policy(role, model=args.model, effort=args.effort)
    except ValueError as exc:
        raise BbxError("cli", "INVALID_ARGUMENTS", str(exc), exit_code=2) from exc


def _handle_review(rt: RuntimeContainer, args: Namespace) -> tuple[dict[str, Any], int]:
    policy = _turn_policy("review", args)
    operands = {
        "repo": str(args.repo), "out": args.out, "plan": args.plan, "prior_review": args.prior_review,
    }
    _check_host_paths(rt, "review", operands)
    _check_verifiers(rt, "review", args.repo, {"gate": args.gate})
    out = Path(args.out).expanduser().absolute() if args.out is not None else None
    started = time.monotonic()
    with rt.occ.open_branch_review(args.repo, args.branch) as review:
        contract = review.contract
        raw_plan = contract.plan or args.plan
        raw_prior = review.prior_review or args.prior_review
        _check_host_paths(rt, "review", {**operands, "plan": raw_plan, "prior_review": raw_prior},
                          child_wt=review.child_wt)
        plan = _source_file(raw_plan, "--plan", "review")
        prior = _source_file(raw_prior, "--prior-review", "review")
        session = _session_from_plan(plan, contract.agy_session_dir or args.agy_session)
        focus = (args.focus or "").strip()
        if not (plan or contract.goal or focus):
            raise BbxError("review", "REVIEW_OBJECTIVE_REQUIRED",
                           "Standalone review requires --plan or --focus.", exit_code=2)
        gate = contract.gate or args.gate
        if gate is None:
            raise BbxError("review", "REVIEW_GATE_REQUIRED", "Standalone review requires --gate.", exit_code=2)
        _check_verifiers(rt, "review", review.sandbox_cwd, {"gate": gate})
        extra_protect = args.protect or []
        protect = list(dict.fromkeys((*contract.protect, *extra_protect)))
        base_evidence = {
            "base_ref": review.base_ref,
            "base_sha": review.main_base_sha,
            "main_base_sha": review.main_base_sha,
        }
        receipt = {**base_evidence, "repo_head_sha": review.head_sha, "instance_id": review.instance_id}
        gate_result = rt.occ.verify_checkout(review.sandbox_cwd, gate)
        if not gate_result["ok"]:
            exit_code = gate_result["exit_code"] or 1
            return {**receipt, "ok": False, "exit_code": exit_code, "reason": "REVIEW_GATE_FAILED",
                    "gate_result": dict(gate_result)}, exit_code

        uses_frozen_objective = bool(contract.plan or (contract.goal and not plan))
        frozen_plan = plan if contract.plan else None
        plan_sha256 = _plan_sha256(frozen_plan)
        if review.aggregated_children_eligible:
            gate_only_eligible = (
                args.focus is None and bool(contract.gate)
                and (not frozen_plan or (plan_sha256 is not None and plan_sha256 == review.aggregated_plan_sha256))
            )
        else:
            gate_only_eligible = (
                review.zero_overlap_eligible
                and (not frozen_plan or (plan_sha256 is not None and plan_sha256 == review.last_plan_sha256))
            )

        def validate_output(path: Path, archive: bool) -> None:
            _check_host_paths(rt, "review", {"out": str(path)}, child_wt=review.child_wt, review_archive=archive)

        if (gate_only_eligible and uses_frozen_objective and not focus
                and set(extra_protect).issubset(contract.protect)):
            evidence = ("Verified that aligned PASS child merges cover the branch diff."
                        if review.aggregated_children_eligible else
                        f"Carried forward the aligned PASS from review round {review.last_passed_round}.")
            summary = (f"{evidence} The gate {gate!r} exited 0 at HEAD {review.head_sha} "
                       f"with {review.base_ref} at {review.main_base_sha}.")
            report = {
                "verdict": "PASS", "intent_aligned": True, "problem_summary": summary,
                "issues": [], "assumptions": [], "open_items": [],
            }
            try:
                record = rt.occ.commit_branch_review(
                    args.repo, review, report, out=out, agy_session_dir=session, validate_output=validate_output,
                    gate_only_refresh=True, frozen_objective_reviewed=True, plan_sha256=plan_sha256,
                )
            except BbxError as exc:
                if exc.code != "BRANCH_REVIEW_PLAN_CHANGED":
                    raise
            else:
                receipt.update(ok=True, exit_code=0, skipped_llm=True, summary=summary)
                return {**receipt, **asdict(record), "out": str(out) if out else record.out_path}, 0
            plan_sha256 = _plan_sha256(frozen_plan)

        prompt = {
            "branch": review.branch,
            "head_sha": review.head_sha,
            **base_evidence,
            "diff_stat": review.diff_stat,
            "protect": protect,
            "gate": gate,
            "gate_verified": {"ok": True, "command": gate, "exit_code": 0},
            "base_refresh_only": review.base_refresh_only,
        }
        prompt.update({key: value for key, value in (
            ("plan", plan), ("goal", contract.goal if not plan else None),
            ("prior_review", prior), ("focus", focus),
        ) if value})
        instructions = (rt.prompts_dir / "CODE_REVIEW_PROMPT.md").read_text(encoding="utf-8")
        schema = _read_json_file(rt.prompts_dir / "CODE_REVIEW_SCHEMA.json", phase="review")
        if not isinstance(schema, Mapping):
            raise BbxError("review", "INVALID_SCHEMA", "The bundled review schema must contain a JSON object.")
        turn = rt.runner.run_turn(TurnRequest(
            cwd=str(review.sandbox_cwd), repo=str(review.child_wt), role="review",
            prompt=json.dumps(prompt, ensure_ascii=False, indent=2), sandbox="cow", model=policy.model,
            effort=policy.effort, multi_agent=args.multi_agent,
            instructions=_prepend_agy_session_guidance(instructions, session), output_schema=schema,
        ))
        # Keep evidence only when the plan bytes agree on both sides of the model turn.
        if plan_sha256 is not None and plan_sha256 != _plan_sha256(frozen_plan):
            plan_sha256 = None

    evt_id = record_codex_turn_event(rt.ledger, args.repo, turn, started)
    receipt.update(
        ok=turn.ok, exit_code=turn.exit_code, session_id=turn.session_id,
        summary=turn.summary, reason=turn.reason, detail=turn.detail, metrics=dict(turn.metrics),
        preflight_event_id=turn.preflight_event_id or evt_id or None,
    )
    if not turn.ok:
        return receipt, turn.exit_code or 1
    try:
        report = json.loads(turn.raw_text or turn.summary)
        if (not isinstance(report, dict) or report.get("verdict") not in ("PASS", "ISSUES_FOUND")
                or not isinstance(report.get("intent_aligned"), bool)):
            raise ValueError("Expected verdict and boolean intent_aligned")
    except (ValueError, RecursionError) as exc:
        raise BbxError("review", "INVALID_REVIEW_REPORT", str(exc)) from exc

    record = rt.occ.commit_branch_review(
        args.repo, review, report, out=out, agy_session_dir=session, validate_output=validate_output,
        frozen_objective_reviewed=uses_frozen_objective, plan_sha256=plan_sha256,
    )
    return {**receipt, **asdict(record), "out": str(out) if out else record.out_path}, 0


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
    _check_host_paths(rt, "update-spec", {"repo": str(args.repo)})
    _check_host_paths(rt, "work", {key: patch.get(key) for key in ("plan", "prior_review")})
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


def _handle_merge_main(rt: RuntimeContainer, args: Namespace) -> tuple[dict[str, Any], int]:
    started = time.monotonic()
    res = dict(rt.occ.merge_main(args.repo, args.branch, args.verified_sha, cleanup=bool(args.cleanup),
                                 confirm=confirm_merge))
    evt_id = safe_append_event(
        rt.ledger,
        FactEventInput(
            component="worktree_occ",
            action="merge_main",
            exit_code=0,
            workspace=str(args.repo),
            repo=str(args.repo),
            duration_ms=int((time.monotonic() - started) * 1000),
            preflight_event_id=merge_receipt_key(args.repo, args.branch, args.verified_sha),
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
    res = dict(rt.occ.merge_branch(args.repo, args.branch, args.verified_sha, cleanup=bool(args.cleanup)))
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


def _handle_exec(rt: RuntimeContainer, args: Namespace) -> tuple[dict[str, Any], int]:
    policy = _turn_policy("exec", args)
    _check_host_paths(rt, "exec", {
        "repo": str(args.repo), "prompt": args.prompt, "instructions": args.instructions,
        "schema": args.schema, "out": args.out,
    })
    if args.prompt_text is not None:
        prompt_text = sys.stdin.read() if args.prompt_text == "-" else args.prompt_text
    else:
        prompt_path = Path(args.prompt).expanduser()
        if not prompt_path.is_file():
            raise BbxError("exec", "PROMPT_NOT_FOUND", f"Missing --prompt file: {prompt_path}", exit_code=2)
        prompt_text = prompt_path.read_text(encoding="utf-8")
    agy_session_dir = _resolve_agy_session(args.agy_session)
    instructions_text: str | None = None
    if args.instructions:
        inst_path = Path(args.instructions).expanduser()
        if not inst_path.is_file():
            raise BbxError("exec", "INSTRUCTIONS_NOT_FOUND", f"Missing --instructions file: {inst_path}", exit_code=2)
        instructions_text = inst_path.read_text(encoding="utf-8")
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
    with checkout as audit_repo:
        repo_head_sha = _repo_head(audit_repo)
        turn = rt.runner.run_turn(
            TurnRequest(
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
        )
        head_drifted = sandbox_mode == "readonly" and _repo_head(audit_repo) != repo_head_sha
    evt_id = record_codex_turn_event(rt.ledger, args.repo, turn, started)
    output_text = turn.raw_text or turn.summary
    out_written: str | None = None
    if args.out and turn.ok:
        out_path = Path(args.out).expanduser()
        _check_host_paths(rt, "exec", {"out": str(out_path)})
        _write_exec_output(out_path, output_text)
        out_written = str(out_path)
    payload: dict[str, Any] = {
        "ok": turn.ok,
        "exit_code": turn.exit_code,
        "sandbox": sandbox_mode,
        "repo_head_sha": None if head_drifted else repo_head_sha,
        "session_id": turn.session_id,
        "summary": turn.summary,
        "raw_text": turn.raw_text,
        "reason": turn.reason,
        "detail": turn.detail,
        "metrics": dict(turn.metrics),
        "preflight_event_id": turn.preflight_event_id or evt_id or None,
        "out": out_written,
    }
    if head_drifted:
        payload["head_drifted"] = True
    return payload, (0 if turn.ok else (turn.exit_code or 1))


def _handle_lead(rt: RuntimeContainer, args: Namespace) -> tuple[dict[str, Any], int]:
    _check_host_paths(rt, "lead", {"repo": str(args.repo)})
    snapshot = rt.occ.active_branch(args.repo, args.branch)
    reply = rt.relay.dispatch(args.repo, snapshot, args.tier, conversation=args.conversation, action=args.action)
    branch = snapshot.target_ref.removeprefix("refs/heads/")
    metadata = {
        "branch": branch, "instance_id": snapshot.instance_id, "contract_version": snapshot.contract_version,
        "conversation": reply.conversation, "recipient": reply.recipient, "tier": args.tier,
        "relay_usage": dict(reply.usage), "relay_duration_ms": reply.duration_ms,
    }
    report = json.loads(reply.report_json)
    details = {**metadata, "report": report}
    if report.get("error"):
        raise BbxError("lead", "LEAD_BLOCKED", str(report["error"]), details=details)
    if report.get("branch") != branch:
        raise BbxError("lead", "LEAD_BRANCH_MISMATCH", branch, details=metadata)
    sha = report.get("verified_sha")
    if (report.get("review_verdict") != "PASS" or report.get("intent_aligned") is not True
            or not isinstance(sha, str) or not sha or sha != report.get("reviewed_sha")):
        raise BbxError("lead", "LEAD_NOT_VERIFIED", branch, details=details)
    try:
        review = rt.occ.verified_delivery(args.repo, snapshot, sha)
    except BbxError as exc:
        exc.details.update(metadata)
        raise
    if report.get("base_ref") != review.base_ref or report.get("base_sha") != review.main_base_sha:
        raise BbxError("lead", "LEAD_BASE_MISMATCH", branch, details=metadata)
    return {"ok": True, **details, "verified_sha": review.reviewed_sha, "review": asdict(review)}, 0


def _handle_status(rt: RuntimeContainer, args: Namespace) -> tuple[dict[str, Any], int]:
    payload: dict[str, Any] = {"ok": True, "contract_version": CLI_CONTRACT_VERSION}
    if args.probe or args.stats:
        snap = rt.runner.probe()
        payload.update(asdict(snap))
        if args.stats:
            payload["ledger_stats"] = asdict(rt.ledger.summarize_recent())
        return payload, (0 if snap.ok else 1)
    if args.repo is not None:
        payload.update(rt.occ.status(args.repo, args.run_id, args.slice_id))
    if args.pool or args.repo is None:
        payload["pool"] = asdict(rt.runner.read_pool_live_status())
    return payload, 0


def _handle_gc(rt: RuntimeContainer, args: Namespace) -> tuple[dict[str, Any], int]:
    res = dict(rt.occ.gc(args.repo, apply=bool(args.apply)))
    return {"ok": True, **res}, 0


_HANDLERS = {
    "branch": _handle_branch,
    "lead": _handle_lead,
    "work": _handle_work,
    "review": _handle_review,
    "run": _handle_run,
    "reverify": _handle_reverify,
    "update-spec": _handle_update_spec,
    "recast": _handle_recast,
    "land-batch": _handle_land_batch,
    "merge-main": _handle_merge_main,
    "merge-branch": _handle_merge_branch,
    "exec": _handle_exec,
    "status": _handle_status,
    "gc": _handle_gc,
}


def main(argv: Sequence[str] | None = None, *, container: RuntimeContainer | None = None) -> int:
    parser = build_bbx_parser(
        _JsonArgumentParser,
        _HANDLERS,
        description="Headless BBX V10 sandboxed worker & OCC runtime",
        resolve_repo=False,
    )
    rt = container
    args = None
    try:
        parsed = parser.parse_args(argv)
        try:
            args = decode_bbx_namespace(parsed)
        except ValueError as exc:
            raise BbxError("cli", "INVALID_ARGUMENTS", str(exc), exit_code=2) from exc
        rt = container if container is not None else build_runtime()
        payload, code = args.handler(rt, args)
        _emit(payload)
        return code
    except BbxError as exc:
        invalid_input = exc.code in {
            "INVALID_SLICES", "INVALID_SLICE", "DUPLICATE_SLICE", "AMBIGUOUS_SPEC",
            "BAD_SLICE_ID", "BAD_RUN_ID", "BAD_BRANCH", "BAD_CHILD_BRANCH", "MAIN_BRANCH_DENY",
            "BAD_BASE_BRANCH", "BAD_BRANCH_CONTRACT", "BAD_COMMIT_OID",
        }
        if args is None or invalid_input or exc.exit_code == 2 or exc.phase in ("budget", "spec", "cli"):
            record_rejection(exc.code, ledger=rt.ledger if rt else None, exit_code=exc.exit_code or 1,
                             repo=str(getattr(args, "repo", "") or ""), budget=exc.phase == "budget")
        _emit(exc.to_payload())
        return exc.exit_code or 1
    except Exception as exc:
        _emit({"ok": False, "phase": "internal", "code": "UNHANDLED_ERROR", "error": str(exc)})
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
