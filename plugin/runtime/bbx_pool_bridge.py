#!/usr/bin/env python3
"""Connect bridge invocations to the pool and the single-shot fallback."""

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import time

from bbx_codex_pool import control
from bbx_pool_home import PROFILE_READER, PROFILE_WORKER, codex_flags, get_config_dir, read_json, write_private
from bbx_pool_policy import SessionState
from bbx_pool_turn import ACTIONS, ANOMALIES, instructions, role_settings
from telemetry_store import append_event, summarize_probe_stats

RUNTIME = Path(__file__).resolve().parent


def exec_arguments(codex, home, cwd, role, effort, session, output, schema):
    model, level, tier, readonly = role_settings(role, effort)
    profile = PROFILE_READER if readonly else PROFILE_WORKER
    command = [codex, "--no-daemon", "-a", "never", "exec", "--cd", cwd]
    if session:
        command.append("resume")
    command += [
        "--skip-git-repo-check", "--ignore-rules", "--json", "-m", model,
        "-c", "default_permissions=" + json.dumps(profile),
        "-c", "model_reasoning_effort=" + json.dumps(level),
        "-c", "service_tier=" + json.dumps(tier),
        "-c", "developer_instructions=" + json.dumps(instructions(readonly), ensure_ascii=False),
        *codex_flags(home), "-o", str(output),
    ]
    if readonly:
        command += ["-c", "project_doc_max_bytes=0"]
    if schema:
        command += ["--output-schema", str(schema)]
    if session:
        command.append(session)
    return command + ["-"]


def fallback(args, home):
    _, effort, tier, _ = role_settings(args.role, args.effort)
    metrics = {"pool_hit": False, "requested_tier": tier, "effort": effort, "resolved_tier": "unknown"}
    if args.session:
        state = SessionState(Path(get_config_dir()), args.session, args.cwd)
        if state.data.get("pending") or state.data.get("compaction_escalated"):
            return (73 if state.data.get("pending") else 79), "", metrics
    measured = args.output.with_name("fallback_metrics.json")
    env = dict(os.environ, CODEX_INITIAL_SESSION_ID=args.session, BBX_FALLBACK_METRICS=str(measured))
    command = exec_arguments(args.codex, home, args.cwd, args.role, args.effort, args.session, args.output, args.schema)
    result = subprocess.run(
        [sys.executable, "-B", str(RUNTIME / "bbx_exec_supervisor.py"), str(args.prompt), args.cwd, str(args.sid_out),
         str(RUNTIME.parent / "scripts" / "codex_net_gateway.py"), *command],
        env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    measured_data = read_json(measured, {})
    rollout = measured_data.pop("rollout", "")
    return result.returncode, rollout, {**metrics, **measured_data}


def record(action, rc, elapsed, workspace="", rollout="", metrics=None, astra=False):
    try:
        anomaly = ANOMALIES.get(rc, "GATE_NONZERO_EXIT" if rc else "ASTRA_ESCALATION" if astra else "NONE")
        append_event(
            component="codex_bridge", action=action, exit_code=rc, is_anomaly=anomaly != "NONE",
            anomaly_type=anomaly, workspace=workspace, codex_rollout=rollout,
            duration_ms=round(elapsed * 1000), metrics=metrics,
        )
    except OSError:
        pass


def run(args):
    home = Path(os.environ["CODEX_HOME"])
    start = time.monotonic()
    schema = read_json(args.schema) if args.schema else None
    if args.schema and not isinstance(schema, dict):
        print("RECEIPT_SCHEMA_INVALID", file=sys.stderr)
        return 70
    request = {
        "role": args.role, "cwd": args.cwd, "repo": args.repo, "session_id": args.session,
        "effort": args.effort, "prompt": args.prompt.read_text(encoding="utf-8"),
        "output_schema": schema,
    }
    child = subprocess.run(
        [sys.executable, "-B", str(RUNTIME / "bbx_codex_pool.py"), "run",
         "--codex", args.codex, "--home", str(home)],
        input=json.dumps(request, ensure_ascii=False), text=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    )
    try:
        result = json.loads(child.stdout) if child.returncode == 0 else {"status": 75}
    except ValueError:
        result = {"status": 75}
    if result.get("fallback"):
        rc, rollout, metrics = fallback(args, home)
    else:
        rc, rollout, metrics = result["status"], result.get("rollout", ""), result.get("metrics", {})
        if session := result.get("session_id"):
            write_private(args.sid_out, (session + "\n").encode())
        if rc == 0 and result.get("final"):
            write_private(args.output, result["final"].encode())
    if not rollout and args.sid_out.is_file():
        sid = args.sid_out.read_text().strip()
        if len(sid) == 36 and all(ch in "0123456789abcdefABCDEF-" for ch in sid):
            rollout = str(next(home.glob(f"sessions/*/*/*/rollout-*{sid}.jsonl"), ""))
    record(ACTIONS[args.role], rc, time.monotonic() - start, args.cwd, rollout, metrics, args.role == "astra")
    if rc:
        name = ANOMALIES.get(rc, "CODEX_RUN_FAILED")
        print(f"[{name}] exit {rc}", file=sys.stderr)
    return rc


def probe_status():
    status = control(Path(get_config_dir()), "status")
    active = status.get("active_turns")
    pid = status.get("pid")
    return {
        "running": status.get("running") is True,
        "stopping": status.get("stopping") is True,
        "active_turns": active if type(active) is int and active >= 0 else 0,
        "pid": pid if type(pid) is int and pid > 0 else None,
    }


def render_receipt(argv):
    parser = argparse.ArgumentParser(prog="bbx_pool_bridge.py render-receipt")
    parser.add_argument("--wt-meta", required=True, help="verified worktree metadata JSON")
    parser.add_argument("--dispatch", required=True, help="path to the verified dispatch")
    parser.add_argument("--raw-receipt", required=True, type=Path)
    parser.add_argument("--receipt-out", required=True, type=Path)
    parser.add_argument("--out-file", required=True)
    parser.add_argument("--sid-file", required=True, type=Path)
    args = parser.parse_args(argv)

    raw = args.raw_receipt.read_bytes()
    receipt = json.loads(raw)
    write_private(args.receipt_out, raw)
    if args.out_file:
        write_private(Path(args.out_file), raw)
    verification = receipt["verification"]
    summary = receipt.get("diff_summary") or "\n".join(commit["summary"] for commit in receipt["commits"])[:800]
    evidence = receipt.get("evidence") or verification["command"] + f" (exit {verification['exit_code']})"
    print(json.dumps({
        "status": receipt["state"], "diff_summary": summary, "evidence": evidence[:600],
        "assumptions": receipt.get("assumptions") or [item[:300] for item in receipt["risks"]],
        "head_sha": receipt["head_sha"],
        "session_id": args.sid_file.read_text().strip() if args.sid_file.is_file() else "",
    }, ensure_ascii=False, separators=(",", ":")))
    return 0


def main():
    if sys.argv[1:2] == ["render-receipt"]:
        return render_receipt(sys.argv[2:])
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
    parser.add_argument("--schema", type=Path)
    args = parser.parse_args()
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
