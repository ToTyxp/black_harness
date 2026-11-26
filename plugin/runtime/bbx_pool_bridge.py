#!/usr/bin/env python3
"""Connect bridge invocations to the pool and the single-shot fallback."""

import argparse
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import time

from bbx_hook_events import classify_bridge_outcome
from bbx_pool_home import (
    get_config_dir, read_json, write_json, write_private,
)
from bbx_pool_turn import ACTIONS, watchdog_limits
from bbx_schema import HEX40_RE
from telemetry_store import append_event, compact_line, summarize_probe_stats

RUNTIME = Path(__file__).resolve().parent
EMPTY_GIT_STAT = "0 files changed"


def exec_arguments(codex, home, cwd, role, effort, session, output, schema):
    from bbx_exec_supervisor import exec_arguments as arguments

    return arguments(codex, home, cwd, role, effort, session, output, schema)


def fallback(args, home):
    from bbx_exec_supervisor import fallback as supervise

    return supervise(args, home)


def record(action, rc, elapsed, workspace="", rollout="", metrics=None, err_str="", raw_diag=""):
    is_anomaly, anomaly = classify_bridge_outcome(rc, err_str)
    try:
        return append_event(
            component="codex_bridge", action=action, exit_code=rc, is_anomaly=is_anomaly,
            anomaly_type=anomaly, workspace=workspace, codex_rollout=rollout,
            duration_ms=round(elapsed * 1000), metrics=metrics, raw_diag=raw_diag,
        )
    except OSError:
        return None


def write_run_anomaly(path, rc, reason):
    if path is not None:
        write_json(path, {"exit_code": rc, "anomaly_reason": reason})


def run(args):
    home = Path(os.environ["CODEX_HOME"])
    start = time.monotonic()
    schema = read_json(args.schema) if args.schema else None
    if args.schema and not isinstance(schema, dict):
        print("RECEIPT_SCHEMA_INVALID", file=sys.stderr)
        write_run_anomaly(args.anomaly_out, 70, "receipt_schema_invalid")
        record(ACTIONS[args.role], 70, time.monotonic() - start, args.cwd, raw_diag="receipt_schema_invalid")
        return 70
    request = {
        "role": args.role, "cwd": args.cwd, "repo": args.repo, "session_id": args.session,
        "effort": args.effort, "prompt": args.prompt.read_text(encoding="utf-8"),
        "output_schema": schema, **watchdog_limits(),
    }
    pool_path = RUNTIME / "bbx_codex_pool.py"
    try:
        spec = importlib.util.spec_from_file_location("bbx_codex_pool", pool_path)
        pool = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(pool)
        run_request = getattr(pool, "run_request", None)
    except (Exception, SystemExit):
        run_request = None
    if callable(run_request):
        try:
            result = run_request(Path(get_config_dir()), args.codex, home.resolve(), request)
        except (Exception, SystemExit):
            # An exception before a response used to surface as a failed pool CLI.
            result = None
    else:
        child = subprocess.run(
            [sys.executable, "-B", str(pool_path), "run", "--codex", args.codex, "--home", str(home)],
            input=json.dumps(request, ensure_ascii=False), text=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )
        try:
            result = json.loads(child.stdout) if child.returncode == 0 else None
        except ValueError:
            result = None
    if not isinstance(result, dict) or type(result.get("status")) is not int:
        result = {"status": 75, "anomaly_reason": "app_server_disconnect"}
    fallback_detail = ""
    if result.get("fallback"):
        rc, rollout, metrics = fallback(args, home)
        reason = metrics.pop("anomaly_reason", "")
        fallback_detail = metrics.pop("error_detail", "")
    else:
        rc, rollout, metrics = result["status"], result.get("rollout", ""), result.get("metrics", {})
        reason = result.get("anomaly_reason")
        if session := result.get("session_id"):
            write_private(args.sid_out, (session + "\n").encode())
        if rc == 0 and result.get("final"):
            write_private(args.output, result["final"].encode())
    if not rollout and args.sid_out.is_file():
        sid = args.sid_out.read_text().strip()
        if len(sid) == 36 and all(ch in "0123456789abcdefABCDEF-" for ch in sid):
            rollout = str(next(home.glob(f"sessions/*/*/*/rollout-*{sid}.jsonl"), ""))
    write_run_anomaly(args.anomaly_out, rc, (reason or "turn_failed") if rc else "")
    details = dict.fromkeys(compact_line(value, 4096) for value in (
        reason or "turn_failed", result.get("anomaly_detail"), result.get("pool_error_detail"),
        fallback_detail,
    ) if rc and isinstance(value, str) and value)
    record(ACTIONS[args.role], rc, time.monotonic() - start, args.cwd, rollout, metrics,
           raw_diag=" | ".join(filter(None, details))[:4096])
    if rc:
        _, anomaly = classify_bridge_outcome(rc)
        name = "CODEX_RUN_FAILED" if anomaly == "GATE_NONZERO_EXIT" else anomaly
        print(f"[{name}] exit {rc}", file=sys.stderr)
    return rc


def probe_status():
    from bbx_codex_pool import control

    status = control(Path(get_config_dir()), "status")
    active = status.get("active_turns")
    pid = status.get("pid")
    return {
        "running": status.get("running") is True,
        "stopping": status.get("stopping") is True,
        "active_turns": active if type(active) is int and active >= 0 else 0,
        "pid": pid if type(pid) is int and pid > 0 else None,
    }


def receipt_git_stat(repo, workspace, expected, head):
    if expected == head or not all(isinstance(sha, str) and HEX40_RE.fullmatch(sha) for sha in (expected, head)):
        return EMPTY_GIT_STAT
    rev_range = f"{expected}..{head}"
    targets = [["-C", repo]] if repo else []
    if workspace:
        step_repo = Path(workspace).resolve() / ".task-tmp" / "step-repo.git"
        if step_repo.is_dir():
            targets.append(["-C", workspace, f"--git-dir={step_repo}"])
    for target in targets:
        command = ["git", *target, "-c", "core.quotepath=false", "diff", "--no-ext-diff", "--no-textconv",
                   "--no-color", "--no-relative", "--stat=120,80,5", rev_range, "--"]
        try:
            lines = subprocess.check_output(command, text=True, errors="replace", stderr=subprocess.DEVNULL).splitlines()
        except (OSError, subprocess.CalledProcessError):
            continue
        if not lines:
            return EMPTY_GIT_STAT
        *rows, short = lines
        files = [line.rsplit(" | ", 1)[0].strip() for line in rows if " | " in line]
        if any(line.strip() == "..." for line in rows):
            files.append("…")
        short = short.strip()
        return compact_line(f"{short} ({', '.join(files)})" if files else short) or EMPTY_GIT_STAT
    return EMPTY_GIT_STAT


def main():
    if sys.argv[1:2] == ["bridge-event"]:
        parser = argparse.ArgumentParser(prog="bbx_pool_bridge.py bridge-event")
        parser.add_argument("--action", required=True)
        parser.add_argument("--rc", type=int, required=True)
        parser.add_argument("--workspace", default="")
        parser.add_argument("--diag", default="")
        event = parser.parse_args(sys.argv[2:])
        record(event.action, event.rc, 0, event.workspace, raw_diag=compact_line(event.diag, 4096) if event.rc else "")
        return 0
    if sys.argv[1:2] == ["probe-event"]:
        rc = int(sys.argv[2])
        record("pool_probe", rc, 0)
        if rc:
            return 0
        pool = probe_status()
        if sys.argv[3:] == ["--stats"]:
            result = {**summarize_probe_stats(), "health": {"cli": True, "gateway": True}, "pool": pool}
            print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
        else:
            print("running" if pool["running"] and not pool["stopping"] else "offline")
        return 0
    parser = argparse.ArgumentParser()
    parser.add_argument("--codex", required=True)
    parser.add_argument("--role", choices=ACTIONS, required=True)
    parser.add_argument("--cwd", required=True)
    parser.add_argument("--repo", default="")
    parser.add_argument("--effort", default=None)
    parser.add_argument("--session", default="")
    parser.add_argument("--prompt", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--sid-out", required=True, type=Path)
    parser.add_argument("--anomaly-out", type=Path)
    parser.add_argument("--schema", type=Path)
    args = parser.parse_args()
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
