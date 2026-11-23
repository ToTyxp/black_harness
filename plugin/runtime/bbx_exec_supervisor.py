#!/usr/bin/env python3
"""Supervise a single Codex CLI invocation and its upstream watchdog."""

import glob, json, os, re, selectors, signal, subprocess, sys, time
from collections import deque
from pathlib import Path

from bbx_pool_home import (
    PROFILE_READER, PROFILE_WORKER, child_environment, codex_flags, get_config_dir, read_json, worker_tmpdir, write_json,
)
from bbx_pool_policy import COMPACTION_ESCALATION, CompactionEscalation, SessionState
from bbx_pool_rpc import error_summary
from bbx_pool_turn import instructions, is_network_error, role_settings, track_tool, watchdog_deadline, watchdog_limits

RUNTIME = Path(__file__).resolve().parent

WS_ERR_PAT = re.compile(r"failed to connect to Responses WebSocket", re.I)
SESS_PAT = re.compile(r"^session id:\s*([0-9a-fA-F-]{8,})\s*$")
ERROR_DETAIL_LIMIT = 2 * 1024
STDERR_LINES = 4
STDERR_LINE_LIMIT = ERROR_DETAIL_LIMIT // (2 * STDERR_LINES)
UPSTREAM_DETAIL_LIMIT = ERROR_DETAIL_LIMIT // 2
STDERR_PENDING_LIMIT = 16 * 1024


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
        try:
            state.begin(args.role, resume=True)
        except CompactionEscalation:
            return COMPACTION_ESCALATION, "", {**metrics, "anomaly_reason": "compaction_escalation"}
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


def main():
    prompt_file = sys.argv[1]
    run_cwd = sys.argv[2]
    sid_out_file = sys.argv[3]
    gateway_py = sys.argv[4]
    cmd = sys.argv[5:]

    limits = watchdog_limits(legacy_network=True)
    supervisor_cfg_dir = os.environ.get("CODEX_BLACKBOX_CONFIG_DIR", "")

    metrics_path = Path(os.environ["BBX_FALLBACK_METRICS"])
    output_bytes = 0
    output_tokens = 0

    try:
        child_env = child_environment(Path(os.environ["CODEX_HOME"]))
        with open(prompt_file, "rb") as stdin_f:
            proc = subprocess.Popen(
                cmd,
                cwd=run_cwd,
                env=child_env,
                stdin=stdin_f,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
    except OSError as exc:
        write_json(metrics_path, {"anomaly_reason": "turn_failed", "error_detail": error_summary(exc)})
        return 1

    sel = selectors.DefaultSelector()
    assert proc.stdout is not None and proc.stderr is not None
    sel.register(proc.stdout, selectors.EVENT_READ, data="stdout")
    sel.register(proc.stderr, selectors.EVENT_READ, data="stderr")

    start_ts = time.monotonic()
    last_progress_ts = start_ts
    consec_net_errs = 0
    active_tools = {}
    ws_degrade_reported = False
    session_id = os.environ.get("CODEX_INITIAL_SESSION_ID", "").strip()
    rollout_path = ""
    prev_rollout_size = -1
    bufs = {"stdout": b"", "stderr": b""}
    stderr_details = deque(maxlen=STDERR_LINES)
    upstream_detail = b""

    def remember_stderr(line):
        if stripped := line.strip():
            stderr_details.append(stripped.encode()[-(STDERR_LINE_LIMIT - 1):])

    def signal_group(signum):
        try:
            os.killpg(proc.pid, signum)
        except PermissionError:
            # A child exiting concurrently may leave a group we cannot signal.
            # Popen.send_signal polls first and tolerates a child that has exited.
            proc.send_signal(signum)

    def kill_pg():
        try:
            signal_group(signal.SIGTERM)
        except ProcessLookupError:
            return
        for _ in range(15):
            if proc.poll() is not None:
                return
            time.sleep(0.1)
        try:
            signal_group(signal.SIGKILL)
        except ProcessLookupError:
            pass

    def _on_term_signal(signum, _frame):
        kill_pg()
        sys.exit(128 + signum)

    signal.signal(signal.SIGTERM, _on_term_signal)
    signal.signal(signal.SIGINT, _on_term_signal)

    def report_ws_degraded() -> None:
        nonlocal ws_degrade_reported
        if ws_degrade_reported or not os.path.isfile(gateway_py):
            return
        ws_degrade_reported = True
        try:
            fb_env = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "HOME": os.path.expanduser("~")}
            if supervisor_cfg_dir:
                fb_env["CODEX_BLACKBOX_CONFIG_DIR"] = supervisor_cfg_dir
            subprocess.Popen(
                [sys.executable, "-B", gateway_py, "mark-ws-degraded"],
                env=fb_env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception:
            pass

    def check_rollout_heartbeat() -> None:
        nonlocal rollout_path, prev_rollout_size, last_progress_ts
        if not session_id:
            return
        if not rollout_path:
            codex_home = os.path.expanduser(os.environ.get("CODEX_HOME") or "~/.codex")
            matches = glob.glob(os.path.join(codex_home, "sessions", "*", "*", "*", f"rollout-*{session_id}.jsonl"))
            if matches:
                rollout_path = matches[-1]
        if rollout_path and os.path.isfile(rollout_path):
            try:
                cur_sz = os.path.getsize(rollout_path)
                if prev_rollout_size >= 0 and cur_sz > prev_rollout_size:
                    last_progress_ts = time.monotonic()
                prev_rollout_size = cur_sz
            except OSError:
                pass

    def handle_line(stream_name, line, size):
        nonlocal last_progress_ts, consec_net_errs, session_id, output_bytes, output_tokens, upstream_detail
        output_bytes += size
        error = line if stream_name == "stderr" else ""
        info = None
        if stream_name == "stdout":
            try:
                event = json.loads(line)
            except ValueError:
                event = None
            if isinstance(event, dict):
                kind = event.get("type")
                if kind == "thread.started":
                    session_id = event.get("thread_id") or session_id
                elif kind == "turn.completed":
                    output_tokens = (event.get("usage") or {}).get("output_tokens", 0)
                elif kind in ("item.started", "item.updated", "item.completed"):
                    track_tool(active_tools, event.get("item") or {}, kind == "item.completed", time.monotonic())
                elif kind in ("error", "turn.failed"):
                    details = event.get("error") if kind == "turn.failed" else event
                    if isinstance(details, dict):
                        error = str(details.get("message") or "")
                        info = details.get("codexErrorInfo")
                    elif isinstance(details, str):
                        error = details
                    if detail := error_summary(details or event, include_info=True):
                        upstream_detail = detail.encode()[:UPSTREAM_DETAIL_LIMIT]
        else:
            remember_stderr(line)
            if match := SESS_PAT.match(line.strip()):
                session_id = match.group(1)

        if is_network_error(error, info):
            consec_net_errs += 1
            if WS_ERR_PAT.search(error):
                report_ws_degraded()
            return
        if line.strip():
            consec_net_errs = 0
            last_progress_ts = time.monotonic()


    def consume(key):
        nonlocal output_bytes
        sname = key.data
        chunk = os.read(key.fileobj.fileno(), 4096)
        if not chunk:
            if bufs[sname]:
                handle_line(sname, bufs[sname].decode("utf-8", errors="replace"), len(bufs[sname]))
            sel.unregister(key.fileobj)
            return
        bufs[sname] += chunk
        while b"\n" in bufs[sname]:
            raw_ln, bufs[sname] = bufs[sname].split(b"\n", 1)
            handle_line(sname, raw_ln.decode("utf-8", errors="replace") + "\n", len(raw_ln) + 1)
            if consec_net_errs >= limits["max_consec_net_errs"]:
                break
        if sname == "stderr" and len(bufs[sname]) > STDERR_PENDING_LIMIT:
            output_bytes += len(bufs[sname]) - STDERR_PENDING_LIMIT
            bufs[sname] = bufs[sname][-STDERR_PENDING_LIMIT:]


    anomaly_reason = ""
    try:
        # Poll the child even after EOF, since it may still be running without either pipe.
        while sel.get_map() or proc.poll() is None:
            if consec_net_errs >= limits["max_consec_net_errs"]:
                anomaly_reason = "upstream_network_errors"
                break
            check_rollout_heartbeat()
            deadline, reason = watchdog_deadline(limits, start_ts, last_progress_ts, active_tools)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                anomaly_reason = reason
                break
            if not sel.get_map():
                try:
                    proc.wait(timeout=min(remaining, 1.0))
                except subprocess.TimeoutExpired:
                    continue
                break
            for key, _ in sel.select(timeout=min(remaining, 1.0)):
                consume(key)
                if consec_net_errs >= limits["max_consec_net_errs"]:
                    anomaly_reason = "upstream_network_errors"
                    break
            if anomaly_reason:
                break
    finally:
        sel.close()

    if sid_out_file and session_id:
        try:
            with open(sid_out_file, "w", encoding="utf-8") as sf:
                sf.write(session_id + "\n")
        except OSError:
            pass

    if anomaly_reason:
        kill_pg()
    rc = proc.wait()
    check_rollout_heartbeat()
    elapsed = time.monotonic() - start_ts
    metrics = {
        "output_tokens": output_tokens,
        "tok_per_sec": round(output_tokens / max(elapsed, 0.001), 2),
        "suppressed_output_bytes": output_bytes,
        "rollout": rollout_path,
        "anomaly_reason": anomaly_reason or ("turn_failed" if rc else ""),
    }
    if anomaly_reason or rc:
        if anomaly_reason:
            remember_stderr(bufs["stderr"].decode("utf-8", "replace").split("\n", 1)[0])
        details = b"\n".join(part for part in (*stderr_details, upstream_detail) if part)
        metrics["error_detail"] = details.decode("utf-8", "ignore")
    write_json(metrics_path, metrics)
    return 75 if anomaly_reason else rc


if __name__ == "__main__":
    sys.exit(main())
