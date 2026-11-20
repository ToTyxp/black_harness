#!/usr/bin/env python3
"""Connect bridge invocations to the pool and the single-shot fallback."""

import argparse
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time

from bbx_codex_pool import control
from bbx_exec_supervisor import watchdog_limits
from bbx_hook_events import classify_bridge_outcome
from bbx_pool_home import (
    PROFILE_READER, PROFILE_WORKER, codex_flags, get_config_dir, read_json, worker_tmpdir, write_json, write_private,
)
from bbx_pool_policy import SessionState
from bbx_pool_turn import ACTIONS, instructions, role_settings
from bbx_schema import (
    HEX40_RE, UUID_RE, SchemaError, _atomic_write_json, validate_dispatch_envelope, validate_receipt_envelope,
)
from telemetry_store import append_event, compact_line, latest_probe_metrics, summarize_probe_stats

RUNTIME = Path(__file__).resolve().parent
EMPTY_GIT_STAT = "0 files changed"
BOARD_PROBES = {
    "resolved_tier": "unknown", "spawn_ms": "-", "tok_per_sec": "-",
    "compaction_count": "-", "suppressed_output_bytes": "-",
}


def validate_worker_dispatch(argv):
    raw_meta, mode, cli_sid, source, is_json, validated_path = argv
    meta = json.loads(raw_meta)
    bound_sid = meta.get("codex_session_id")
    if mode == "resume-worker" and bound_sid and bound_sid.lower() != cli_sid.lower():
        print(
            f"SESSION_HIJACK_DENY: 传入 session_id ({cli_sid}) 与该工作树绑定的会话 ({bound_sid}) 不匹配！",
            file=sys.stderr,
        )
        return 64
    if is_json != "1":
        return 0

    raw_disp = json.loads(Path(source).read_text(encoding="utf-8"))
    try:
        disp = validate_dispatch_envelope(
            raw_disp,
            repo_dir=meta.get("repo_real") or "",
            expected_session_id=(bound_sid or cli_sid or None) if mode == "resume-worker" else None,
        )
    except SchemaError as exc:
        print(f"{exc.code}: {exc.message}", file=sys.stderr)
        return exc.exit_code
    if mode == "run-worker" and disp["kind"] != "initial":
        print("DISPATCH_KIND_MISMATCH: run-worker requires dispatch kind='initial'", file=sys.stderr)
        return 64
    if mode == "resume-worker" and disp["kind"] not in ("review_delta", "continuation"):
        print("DISPATCH_KIND_MISMATCH: resume-worker requires 'review_delta' or 'continuation'", file=sys.stderr)
        return 64
    if disp["module_id"] != meta.get("module_id") or disp["base_sha"] != meta.get("k_sha"):
        print("DISPATCH_META_MISMATCH: dispatch module_id or base_sha does not match registered clone!", file=sys.stderr)
        return 64
    exp_head = meta.get("expected_head_sha") or meta.get("k_sha")
    if disp["expected_head_sha"] != exp_head:
        print(
            f"DISPATCH_HEAD_MISMATCH: dispatch expected_head_sha ({disp['expected_head_sha']}) != registered ({exp_head})!",
            file=sys.stderr,
        )
        return 64

    # Freeze the original envelope and provide a normalized copy for this run.
    disp_dir = Path(meta["common_git"]) / "gate-receipts" / "dispatches"
    disp_dir.mkdir(parents=True, exist_ok=True)
    _atomic_write_json(str(disp_dir / f"{disp['dispatch_id']}.json"), raw_disp)
    _atomic_write_json(validated_path, disp)
    return 0


def prepare_worker_prompt(argv):
    out_dir, source, is_json, task_tmp = argv
    if is_json == "1":
        disp = json.loads(Path(source).read_text(encoding="utf-8"))
        _atomic_write_json(str(Path(task_tmp) / "scope.json"), disp["scope"])
        header = (
            "## BBX V7 Structured Task Envelope (bbx.dispatch.v1)\n"
            "- Read referenced files directly from repository paths in `context_refs`.\n"
            "- Record atomic progress commits in this single sprint via `./.task-tmp/bbx-step-git add ...` and `./.task-tmp/bbx-step-git commit ...`.\n"
            "- Output ONLY a valid JSON object conforming strictly to `bbx.receipt.v1`.\n\n```json\n"
        )
        prompt = (header + json.dumps(disp, ensure_ascii=False, indent=2) + "\n```\n").encode("utf-8")
    else:
        prompt = Path(source).read_bytes()
    fd, out_path = tempfile.mkstemp(prefix="eff_prompt_", suffix=".md", dir=out_dir)
    with os.fdopen(fd, "wb") as output:
        os.fchmod(output.fileno(), 0o600)
        output.write(prompt)
    print(out_path)
    return 0


def ensure_safe_task_tmp(workspace):
    task_tmp = Path(os.path.realpath(workspace)) / ".task-tmp"
    if task_tmp.is_symlink():
        print(f"SECURITY_DENY: .task-tmp 严禁为符号链接 ({task_tmp})！", file=sys.stderr)
        return 94
    os.makedirs(task_tmp, mode=0o700, exist_ok=True)
    st = task_tmp.lstat()
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
        print(f"SECURITY_DENY: .task-tmp 归属或文件类型异常 ({task_tmp})！", file=sys.stderr)
        return 94
    task_tmp.chmod(0o700)
    print(task_tmp)
    return 0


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
        command += ["-c", "project_doc_max_bytes=0", "--disable", "multi_agent"]
    else:
        command += ["-c", "shell_environment_policy.set.TMPDIR=" + json.dumps(str(worker_tmpdir(cwd)), ensure_ascii=False)]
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
        if state.data.get("compaction_escalated"):
            return 79, "", {**metrics, "anomaly_reason": "compaction_escalation"}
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


def record(action, rc, elapsed, workspace="", rollout="", metrics=None, err_str=""):
    is_anomaly, anomaly = classify_bridge_outcome(rc, err_str)
    try:
        append_event(
            component="codex_bridge", action=action, exit_code=rc, is_anomaly=is_anomaly,
            anomaly_type=anomaly, workspace=workspace, codex_rollout=rollout,
            duration_ms=round(elapsed * 1000), metrics=metrics,
        )
    except OSError:
        pass


def write_run_anomaly(path, rc, reason):
    if path is not None:
        write_json(path, {"exit_code": rc, "anomaly_reason": reason})


def write_worker_anomaly(argv):
    task_tmp, raw_meta, dispatch_path, phase, exit_code, session, *turn = argv
    meta = json.loads(raw_meta)
    dispatch = read_json(Path(dispatch_path), {}) if dispatch_path else {}
    expected = meta.get("expected_head_sha") or meta.get("k_sha", "")
    anomaly = {
        "dispatch_id": dispatch.get("dispatch_id", ""),
        "phase": phase, "exit_code": int(exit_code),
        "anomaly_reason": "gateway_preflight_failed" if phase == "preflight" else "turn_failed",
        "codex_session_id": session if UUID_RE.fullmatch(session) else None,
        "previous_head_sha": expected, "salvaged_head_sha": expected,
        "salvaged_commit_count": 0, "salvage_rejected_reason": "",
    }
    if turn:
        sid_path, reason_path, salvage_path, salvage_rc = turn
        try:
            captured = Path(sid_path).read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            captured = ""
        if UUID_RE.fullmatch(captured):
            anomaly["codex_session_id"] = captured
        reason = read_json(Path(reason_path), {}).get("anomaly_reason")
        if isinstance(reason, str) and reason:
            anomaly["anomaly_reason"] = reason
        if salvage_path:
            apply_salvage_result(anomaly, Path(salvage_path), int(salvage_rc))
    _atomic_write_json(str(Path(task_tmp) / "worker-anomaly.json"), anomaly)
    return 0


def apply_salvage_result(anomaly, path, rc):
    if rc == 64:
        anomaly["salvage_rejected_reason"] = "salvage_not_available"
        return
    result = read_json(path, None)
    if not isinstance(result, dict):
        anomaly["salvage_rejected_reason"] = "salvage_failed"
        return
    for key in ("previous_head_sha", "salvaged_head_sha"):
        sha = result.get(key)
        if isinstance(sha, str) and HEX40_RE.fullmatch(sha):
            anomaly[key] = sha
    count = result.get("salvaged_commit_count", result.get("salvaged_count"))
    if type(count) is int and count >= 0:
        anomaly["salvaged_commit_count"] = count
    rejected = result.get("salvage_rejected_reason", result.get("rejected_reason"))
    anomaly["salvage_rejected_reason"] = rejected if isinstance(rejected, str) else ("salvage_failed" if rc else "")


def is_salvaged_completion(argv):
    task_tmp, dispatch_path, receipt_path, expected = argv
    dispatch = read_json(Path(dispatch_path), {})
    receipt = read_json(Path(receipt_path), {})
    if (dispatch.get("kind") != "continuation" or expected == dispatch["base_sha"]
            or receipt.get("commits") != [] or receipt.get("head_sha") != expected):
        return 1
    step_repo = Path(task_tmp) / "step-repo.git"
    if step_repo.is_symlink() or not step_repo.is_dir():
        return 1
    ref = subprocess.run(
        ["git", f"--git-dir={step_repo}", "show-ref", "--verify", "--hash", "refs/heads/step"],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
    )
    return 0 if ref.returncode == 0 and ref.stdout.strip() == expected else 1


def run(args):
    home = Path(os.environ["CODEX_HOME"])
    start = time.monotonic()
    schema = read_json(args.schema) if args.schema else None
    if args.schema and not isinstance(schema, dict):
        print("RECEIPT_SCHEMA_INVALID", file=sys.stderr)
        write_run_anomaly(args.anomaly_out, 70, "receipt_schema_invalid")
        return 70
    request = {
        "role": args.role, "cwd": args.cwd, "repo": args.repo, "session_id": args.session,
        "effort": args.effort, "prompt": args.prompt.read_text(encoding="utf-8"),
        "output_schema": schema, **watchdog_limits(),
    }
    child = subprocess.run(
        [sys.executable, "-B", str(RUNTIME / "bbx_codex_pool.py"), "run",
         "--codex", args.codex, "--home", str(home)],
        input=json.dumps(request, ensure_ascii=False), text=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    )
    try:
        result = json.loads(child.stdout) if child.returncode == 0 else None
    except ValueError:
        result = None
    if not isinstance(result, dict) or type(result.get("status")) is not int:
        result = {"status": 75, "anomaly_reason": "app_server_disconnect"}
    if result.get("fallback"):
        rc, rollout, metrics = fallback(args, home)
        reason = metrics.pop("anomaly_reason", "")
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
    record(ACTIONS[args.role], rc, time.monotonic() - start, args.cwd, rollout, metrics)
    if rc:
        _, anomaly = classify_bridge_outcome(rc)
        name = "CODEX_RUN_FAILED" if anomaly == "GATE_NONZERO_EXIT" else anomaly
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
        command = ["git", *target, "-c", "core.quotepath=false", "diff",
                   "--no-ext-diff", "--no-textconv", "--no-color", "--no-relative"]
        try:
            options = {"text": True, "errors": "replace", "stderr": subprocess.DEVNULL}
            short = subprocess.check_output([*command, "--shortstat", rev_range, "--"], **options).strip()
            stat = subprocess.check_output([*command, "--stat=120,80,5", rev_range, "--"], **options)
        except (OSError, subprocess.CalledProcessError):
            continue
        files = [line.rsplit(" | ", 1)[0].strip() for line in stat.splitlines() if " | " in line]
        if any(line.strip() == "..." for line in stat.splitlines()):
            files.append("…")
        return compact_line(f"{short} ({', '.join(files)})" if files else short) or EMPTY_GIT_STAT
    return EMPTY_GIT_STAT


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
    try:
        receipt = json.loads(raw)
        if not isinstance(receipt, dict) or "schema" in receipt:
            receipt = validate_receipt_envelope(receipt)
    except SchemaError as exc:
        print(f"{exc.code}: {exc.message}", file=sys.stderr)
        return exc.exit_code
    write_private(args.receipt_out, raw)
    if args.out_file:
        write_private(Path(args.out_file), raw)

    meta = json.loads(args.wt_meta)
    dispatch = read_json(Path(args.dispatch))
    repo = meta.get("repo_real", "")
    workspace = meta.get("wt_real") or repo
    if args.receipt_out.parent.name == ".task-tmp":
        workspace = str(args.receipt_out.parent.parent.resolve())
    module_id = receipt.get("module_id") or dispatch.get("module_id") or meta.get("module_id") or ""
    goal = compact_line(meta.get("goal") or "") or compact_line(module_id) or "无"
    intent = compact_line(dispatch.get("intent") or "") or compact_line(dispatch.get("objective") or "")
    head = receipt.get("head_sha", "")
    git_stat = receipt_git_stat(repo, workspace, dispatch.get("expected_head_sha"), head)
    metrics = latest_probe_metrics(workspace)
    probe_summary = " ".join(f"{key}={metrics.get(key, default)}" for key, default in BOARD_PROBES.items())
    evidence = receipt.get("evidence", "")
    assumptions = receipt.get("assumptions")
    if assumptions is None:
        assumptions = [line for item in receipt.get("risks", []) if (line := compact_line(item, 60))]
    reef = [line for item in assumptions if (line := compact_line(item))] or ["无"]
    if line := compact_line(evidence):
        reef.append(line)
    board = "\n".join((
        f"🎯 发信冻结: [{goal}] {intent}".rstrip(),
        f"📦 Git 真值: {git_stat} | {probe_summary}",
        f"⚠️ 中文暗礁: {'；'.join(reef)}",
    ))
    try:
        append_event(
            component="codex_bridge", action="render_receipt", exit_code=0, is_anomaly=False,
            workspace=workspace, git_stat=git_stat, goal=goal, intent=intent,
        )
    except OSError:
        pass
    print(json.dumps({
        "status": receipt.get("state", "failed"), "head_sha": head,
        "session_id": args.sid_file.read_text().strip() if args.sid_file.is_file() else "",
        "git_stat": git_stat, "evidence": evidence, "assumptions": assumptions, "board": board,
    }, ensure_ascii=False, separators=(",", ":")))
    return 0


def main():
    if sys.argv[1:2] == ["write-worker-anomaly"]:
        return write_worker_anomaly(sys.argv[2:])
    if sys.argv[1:2] == ["is-salvaged-completion"]:
        return is_salvaged_completion(sys.argv[2:])
    if sys.argv[1:2] == ["ensure-safe-task-tmp"]:
        return ensure_safe_task_tmp(sys.argv[2])
    if sys.argv[1:2] == ["validate-worker-dispatch"]:
        return validate_worker_dispatch(sys.argv[2:])
    if sys.argv[1:2] == ["prepare-worker-prompt"]:
        return prepare_worker_prompt(sys.argv[2:])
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
    parser.add_argument("--anomaly-out", type=Path)
    parser.add_argument("--schema", type=Path)
    args = parser.parse_args()
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
