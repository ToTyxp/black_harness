#!/usr/bin/env python3
"""Headless BBX V10 CLI router assembled exclusively from contract ports."""

from __future__ import annotations

from argparse import ArgumentParser
from contextlib import nullcontext
from dataclasses import asdict
from hashlib import sha256
import json
from math import isfinite
import os
from pathlib import Path
import re
from stat import S_ISREG
import subprocess
import sys
import time
from typing import Any, Mapping, Sequence
from uuid import uuid4

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from assembly.container import RuntimeContainer, build_runtime, safe_append_event, turn_anomaly_type
from contracts.cli_contract import (
    CLI_CONTRACT_VERSION, build_bbx_parser, is_bbx_help_argv, parse_bbx_subcommand_args,
    parse_string_list_option, validate_bbx_subcommand_options,
)
from contracts.ledger_contract import FactEventInput
from contracts.runner_contract import TurnRequest
from contracts.worktree_contract import DEFAULT_HEAD_START_SEC
from vocab import BbxError, parse_branch_ref, parse_commit_oid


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


def _parse_max_attempts(raw: str | None, *, default: int) -> int:
    if raw is None:
        return default
    try:
        attempts = int(raw)
        if attempts > 0:
            return attempts
    except ValueError:
        pass
    raise BbxError("cli", "INVALID_ARGUMENTS", "--max-attempts requires a positive integer", exit_code=2)


def _parse_head_start(raw: str | None) -> float:
    if raw is None:
        return DEFAULT_HEAD_START_SEC
    try:
        seconds = float(raw)
        if isfinite(seconds) and seconds >= 0:
            return seconds
    except ValueError:
        pass
    raise BbxError("cli", "INVALID_ARGUMENTS", "--head-start-sec requires a finite nonnegative number", exit_code=2)


def _read_json_arg(raw: str, *, phase: str) -> Any:
    try:
        return json.load(sys.stdin) if raw == "-" else json.loads(raw)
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


_AGY_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
_WORK_METRICS = (
    "batch_wall_ms", "critical_path_ms", "parallel_speedup_ratio", "coordinator_wakeups",
    "auto_healed_slices", "loop_breakers_tripped",
)


def _resolve_agy_session(raw: str | None) -> str | None:
    if raw is None:
        return None
    brain = Path.home() / ".gemini" / "antigravity" / "brain"
    path = brain / raw if _AGY_ID.fullmatch(raw) else Path(raw)
    try:
        root = brain.resolve()
        if (path.is_absolute() and path.parent in (brain, root) and _AGY_ID.fullmatch(path.name)
                and not path.is_symlink() and path.is_dir()):
            return str(path.resolve())
    except (OSError, ValueError, RuntimeError):
        pass
    raise BbxError("cli", "AGY_SESSION_NOT_FOUND", f"Missing AGY session directory: {raw!r}", exit_code=2)


def merge_receipt_key(repo: str | Path, branch: str, verified_sha: str) -> str | None:
    """Identify a successful merge by its canonical repository, target ref, and commit."""
    try:
        ref = parse_branch_ref(branch)
        if "/" not in branch:
            ref = parse_branch_ref(f"feat/{branch}")
        oid = parse_commit_oid(verified_sha)
    except BbxError:
        return None
    if not ref.startswith("refs/heads/feat/"):
        return None
    digest = sha256(f"{repo}\0{ref}\0{oid}".encode("utf-8", "surrogateescape")).hexdigest()
    return f"merge_cli_{digest}"


def _validate_options(subcommand: str, tokens: Sequence[str]) -> None:
    options, positionals = parse_bbx_subcommand_args(subcommand, tokens)
    if options is None:
        raise BbxError("cli", "INVALID_ARGUMENTS", f"Invalid {subcommand} arguments", exit_code=2)
    if error := validate_bbx_subcommand_options(subcommand, options, positionals=positionals):
        raise BbxError("cli", "INVALID_ARGUMENTS", error, exit_code=2)


def _make_handlers(rt: RuntimeContainer) -> dict[str, Any]:
    def h_work(args: Any) -> tuple[dict[str, Any], int]:
        agy_session_dir = _resolve_agy_session(args.agy_session)
        if args.intent is not None:
            slices = [{
                "slice_id": "s1",
                "intent": args.intent,
                "verify_cmd": args.verify_cmd,
                "scope": {
                    "allowed": parse_string_list_option("--allow", args.allow) if args.allow is not None else ["**"],
                    "protected": parse_string_list_option("--protect", args.protect) if args.protect is not None else [],
                },
                "context_refs": parse_string_list_option("--context-refs", args.context_refs)
                if args.context_refs is not None else [],
            }]
            first_intent = args.intent
        else:
            if args.slices_file is not None:
                slices = _read_json_file(Path(args.slices_file), phase="work")
            else:
                slices = _read_json_arg(args.slices, phase="work")
            if not isinstance(slices, list) or any(not isinstance(item, dict) for item in slices):
                raise BbxError("work", "INVALID_SLICES", "Expected a JSON array of slices", exit_code=2)
            first = slices[0] if slices else {}
            first_spec = first.get("spec", first)
            first_intent = first_spec.get("intent") if isinstance(first_spec, Mapping) else None
            if args.protect is not None:
                batch_protect = parse_string_list_option("--protect", args.protect)
                for item in slices:
                    spec = item.get("spec", item)
                    scope = spec.get("scope", {}) if isinstance(spec, dict) else None
                    protected = scope.get("protected", []) if isinstance(scope, dict) else None
                    if not isinstance(protected, list) or any(not isinstance(glob, str) for glob in protected):
                        raise BbxError("spec", "BAD_SLICE_SPEC", "Expected a scope with a protected path array")
                    spec["scope"] = {**scope, "protected": list(dict.fromkeys([*protected, *batch_protect]))}
        for item in slices:
            spec = item.get("spec", item)
            if not isinstance(spec, dict):
                continue
            cmd = spec.get("verify_cmd")
            if cmd is None or isinstance(cmd, str) and not cmd.strip():
                cmd = args.verify_cmd or ""
            if isinstance(cmd, str) and (reason := rt.guard.validate_verify_command(cmd, str(args.repo))):
                raise BbxError("work", "VERIFY_CMD_DISALLOWED", reason, exit_code=2)
        res = dict(rt.occ.work(
            args.repo, branch=args.branch, goal=args.goal or first_intent or args.branch, slices=slices,
            run_id=args.run_id, model=args.model, effort=args.effort,
            max_attempts=_parse_max_attempts(args.max_attempts, default=2),
            head_start_sec=_parse_head_start(args.head_start_sec), race=int(args.race or 1),
            default_verify_cmd=args.verify_cmd, agy_session_dir=agy_session_dir,
        ))
        ok = bool(res.get("ok"))
        exit_code = 0 if ok else 1
        evt_id = safe_append_event(
            rt.ledger,
            FactEventInput(
                component="worktree_occ",
                action="work",
                exit_code=exit_code,
                is_anomaly=not ok,
                anomaly_type="NONE" if ok else "VERIFY_CMD_FAILED",
                workspace=str(args.repo),
                repo=str(args.repo),
                duration_ms=int(res.get("batch_wall_ms", 0)),
                metrics={key: res[key] for key in _WORK_METRICS if key in res} or None,
            ),
        )
        if evt_id:
            res["preflight_event_id"] = evt_id
        return res, exit_code

    def h_run(args: Any) -> tuple[dict[str, Any], int]:
        expect_round = _parse_expect_round(args.expect_round)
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
                max_attempts=_parse_max_attempts(args.max_attempts, default=1),
                race=int(args.race or 1),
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

    def h_reverify(args: Any) -> tuple[dict[str, Any], int]:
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

    def h_update_spec(args: Any) -> tuple[dict[str, Any], int]:
        patch = _read_json_arg(args.patch, phase="update-spec")
        if args.patch == "-":
            error = validate_bbx_subcommand_options("update-spec", {"--patch": json.dumps(patch)})
            if error:
                raise BbxError("cli", "INVALID_ARGUMENTS", error, exit_code=2)
        res = dict(rt.occ.update_spec(args.repo, args.run_id, args.slice_id, patch=patch))
        return {"ok": True, **res}, 0

    def h_recast(args: Any) -> tuple[dict[str, Any], int]:
        res = dict(rt.occ.recast_slice(args.repo, args.run_id, args.slice_id, reason=args.reason or ""))
        return {"ok": True, **res}, 0

    def h_land_batch(args: Any) -> tuple[dict[str, Any], int]:
        started = time.monotonic()
        res = dict(rt.occ.land_batch(args.repo, args.run_id, cleanup=bool(args.cleanup), handoff=bool(args.handoff)))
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

    def h_merge_main(args: Any) -> tuple[dict[str, Any], int]:
        started = time.monotonic()
        res = dict(rt.occ.merge_main(args.repo, args.branch, args.verified_sha, cleanup=bool(args.cleanup)))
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

    def h_exec(args: Any) -> tuple[dict[str, Any], int]:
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
        if agy_session_dir is not None:
            guidance = (
                f"AGY session context is in {agy_session_dir} (plan artifacts, scratch/, transcript.jsonl). "
                "Read only and never modify this directory."
            )
            instructions_text = f"{guidance}\n{instructions_text}" if instructions_text else guidance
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
                    model=args.model,
                    effort=args.effort,
                    instructions=instructions_text,
                    output_schema=schema_obj,
                    session_id=args.session,
                    multi_agent=bool(args.multi_agent),
                )
            )
            head_drifted = sandbox_mode == "readonly" and _repo_head(audit_repo) != repo_head_sha
        duration_ms = int((time.monotonic() - started) * 1000)
        anomaly = turn_anomaly_type(turn)
        evt_id = safe_append_event(
            rt.ledger,
            FactEventInput(
                component="codex_runner",
                action="turn_complete" if turn.ok else "turn_failed",
                exit_code=turn.exit_code,
                is_anomaly=anomaly != "NONE",
                anomaly_type=anomaly,
                workspace=str(args.repo),
                repo=str(args.repo),
                raw_diag=turn.detail or turn.reason,
                duration_ms=duration_ms,
                metrics=turn.metrics,
                preflight_event_id=turn.preflight_event_id,
            ),
        )
        output_text = turn.raw_text or turn.summary
        out_written: str | None = None
        if args.out and turn.ok:
            out_path = Path(args.out).expanduser()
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

    def h_status(args: Any) -> tuple[dict[str, Any], int]:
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

    def h_gc(args: Any) -> tuple[dict[str, Any], int]:
        res = dict(rt.occ.gc(args.repo, apply=bool(args.apply)))
        return {"ok": True, **res}, 0

    return {
        "work": h_work,
        "run": h_run,
        "reverify": h_reverify,
        "update-spec": h_update_spec,
        "recast": h_recast,
        "land-batch": h_land_batch,
        "merge-main": h_merge_main,
        "exec": h_exec,
        "status": h_status,
        "gc": h_gc,
    }


def main(argv: Sequence[str] | None = None, *, container: RuntimeContainer | None = None) -> int:
    raw_argv = list(sys.argv if argv is None else ["bbx", *argv])
    if is_bbx_help_argv(raw_argv):
        rt_help = container or build_runtime()
        parser_help = build_bbx_parser(
            ArgumentParser,
            _make_handlers(rt_help),
            description="Headless BBX V10 sandboxed worker & OCC runtime",
        )
        parser_help.parse_args(raw_argv[1:])
        return 0

    rt = container or build_runtime()
    parser = build_bbx_parser(
        _JsonArgumentParser,
        _make_handlers(rt),
        description="Headless BBX V10 sandboxed worker & OCC runtime",
    )
    try:
        parsed = parser.parse_args(raw_argv[1:])
        _validate_options(parsed.command, raw_argv[2:])
        payload, code = parsed.handler(parsed)
        _emit(payload)
        return code
    except BbxError as exc:
        _emit(exc.to_payload())
        return exc.exit_code or 1
    except Exception as exc:
        _emit({"ok": False, "phase": "internal", "code": "UNHANDLED_ERROR", "error": str(exc)})
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
