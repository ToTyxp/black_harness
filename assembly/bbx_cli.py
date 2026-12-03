#!/usr/bin/env python3
"""Headless BBX V10 CLI router assembled exclusively from contract ports."""

from __future__ import annotations

from argparse import ArgumentParser
from dataclasses import asdict
import json
from math import isfinite
from pathlib import Path
import sys
import time
from typing import Any, Mapping, Sequence

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from assembly.container import RuntimeContainer, build_runtime, safe_append_event, turn_anomaly_type
from contracts.cli_contract import build_bbx_parser, is_bbx_help_argv
from contracts.ledger_contract import FactEventInput
from contracts.runner_contract import TurnRequest
from contracts.worktree_contract import DEFAULT_HEAD_START_SEC
from vocab import BbxError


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
    except ValueError as exc:
        raise BbxError(phase, "INVALID_JSON", f"Malformed JSON argument: {exc}", exit_code=2) from exc


def _read_json_file(path: Path, *, phase: str) -> Any:
    try:
        return json.loads(path.expanduser().read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise BbxError(phase, "INVALID_JSON_FILE", f"{path}: {exc}", exit_code=2) from exc


def _emit(payload: Mapping[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _make_handlers(rt: RuntimeContainer) -> dict[str, Any]:
    def h_child_create(args: Any) -> tuple[dict[str, Any], int]:
        info = rt.occ.child_create(args.repo, args.branch)
        return {"ok": True, **asdict(info)}, 0

    def h_batch_init(args: Any) -> tuple[dict[str, Any], int]:
        if args.slices_file is not None:
            slices = _read_json_file(Path(args.slices_file), phase="batch-init")
        else:
            slices = _read_json_arg(args.slices, phase="batch-init")
        if not isinstance(slices, list):
            raise BbxError("batch-init", "INVALID_SLICES", "Expected a JSON array of slices", exit_code=2)
        res = dict(rt.occ.batch_init(args.repo, branch=args.branch, goal=args.goal, slices=slices, run_id=args.run_id))
        return {"ok": True, **res}, 0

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

    def h_run_batch(args: Any) -> tuple[dict[str, Any], int]:
        res = dict(rt.occ.run_batch(
            args.repo,
            args.run_id,
            model=args.model,
            effort=args.effort,
            auto_stage=bool(args.auto_stage),
            max_attempts=_parse_max_attempts(args.max_attempts, default=2),
            head_start_sec=_parse_head_start(args.head_start_sec),
        ))
        ok = bool(res["ok"])
        exit_code = 0 if ok else 1
        evt_id = safe_append_event(
            rt.ledger,
            FactEventInput(
                component="worktree_occ",
                action="run_batch",
                exit_code=exit_code,
                is_anomaly=not ok,
                anomaly_type="NONE" if ok else "VERIFY_CMD_FAILED",
                workspace=str(args.repo),
                repo=str(args.repo),
                duration_ms=int(res.get("batch_wall_ms", 0)),
                metrics={key: res[key] for key in (
                    "batch_wall_ms",
                    "critical_path_ms",
                    "parallel_speedup_ratio",
                    "coordinator_wakeups",
                    "auto_healed_slices",
                    "loop_breakers_tripped",
                )},
            ),
        )
        if evt_id:
            res["preflight_event_id"] = evt_id
        return res, exit_code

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
        if not isinstance(patch, Mapping):
            raise BbxError("update-spec", "INVALID_PATCH", "Expected a JSON object patch", exit_code=2)
        res = dict(rt.occ.update_spec(args.repo, args.run_id, args.slice_id, patch=patch))
        return {"ok": True, **res}, 0

    def h_stage(args: Any) -> tuple[dict[str, Any], int]:
        res = dict(rt.occ.stage_slice(args.repo, args.run_id, args.slice_id, cleanup=bool(args.cleanup)))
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
        prompt_path = Path(args.prompt).expanduser()
        if not prompt_path.is_file():
            raise BbxError("exec", "PROMPT_NOT_FOUND", f"Missing --prompt file: {prompt_path}", exit_code=2)
        prompt_text = prompt_path.read_text(encoding="utf-8")
        instructions_text: str | None = None
        if args.instructions:
            inst_path = Path(args.instructions).expanduser()
            if not inst_path.is_file():
                raise BbxError("exec", "INSTRUCTIONS_NOT_FOUND", f"Missing --instructions file: {inst_path}", exit_code=2)
            instructions_text = inst_path.read_text(encoding="utf-8")
        schema_obj: Mapping[str, Any] | None = None
        if args.schema:
            loaded = _read_json_file(Path(args.schema), phase="exec")
            if not isinstance(loaded, Mapping):
                raise BbxError("exec", "INVALID_SCHEMA", "--schema must contain a JSON object", exit_code=2)
            schema_obj = loaded

        sandbox_mode = args.sandbox or "readonly"
        started = time.monotonic()
        if sandbox_mode == "cow":
            with rt.occ.create_cow_sandbox(args.repo) as cow_dir:
                turn = rt.runner.run_turn(
                    TurnRequest(
                        cwd=str(cow_dir),
                        repo=str(args.repo),
                        prompt=prompt_text,
                        sandbox="cow",
                        model=args.model,
                        effort=args.effort,
                        instructions=instructions_text,
                        output_schema=schema_obj,
                        session_id=args.session,
                        multi_agent=bool(args.multi_agent),
                    )
                )
        else:
            turn = rt.runner.run_turn(
                TurnRequest(
                    cwd=str(args.repo),
                    repo=str(args.repo),
                    prompt=prompt_text,
                    sandbox="readonly",
                    model=args.model,
                    effort=args.effort,
                    instructions=instructions_text,
                    output_schema=schema_obj,
                    session_id=args.session,
                    multi_agent=bool(args.multi_agent),
                )
            )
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
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(output_text, encoding="utf-8")
            out_written = str(out_path)
        payload: dict[str, Any] = {
            "ok": turn.ok,
            "exit_code": turn.exit_code,
            "sandbox": sandbox_mode,
            "session_id": turn.session_id,
            "summary": turn.summary,
            "raw_text": turn.raw_text,
            "reason": turn.reason,
            "detail": turn.detail,
            "metrics": dict(turn.metrics),
            "preflight_event_id": turn.preflight_event_id or evt_id or None,
            "out": out_written,
        }
        return payload, (0 if turn.ok else (turn.exit_code or 1))

    def h_probe(args: Any) -> tuple[dict[str, Any], int]:
        snap = rt.runner.probe()
        payload: dict[str, Any] = {"ok": snap.ok, **asdict(snap)}
        if args.stats:
            payload["ledger_stats"] = asdict(rt.ledger.summarize_recent())
        return payload, (0 if snap.ok else 1)

    def h_status(args: Any) -> tuple[dict[str, Any], int]:
        payload: dict[str, Any] = {"ok": True}
        if args.repo is not None:
            payload.update(rt.occ.status(args.repo, args.run_id, args.slice_id))
        if args.pool or args.repo is None:
            payload["pool"] = asdict(rt.runner.read_pool_live_status())
        return payload, 0

    def h_gc(args: Any) -> tuple[dict[str, Any], int]:
        res = dict(rt.occ.gc(args.repo, apply=bool(args.apply)))
        return {"ok": True, **res}, 0

    return {
        "child-create": h_child_create,
        "batch-init": h_batch_init,
        "run": h_run,
        "run-batch": h_run_batch,
        "reverify": h_reverify,
        "update-spec": h_update_spec,
        "stage": h_stage,
        "recast": h_recast,
        "land-batch": h_land_batch,
        "merge-main": h_merge_main,
        "exec": h_exec,
        "probe": h_probe,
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
