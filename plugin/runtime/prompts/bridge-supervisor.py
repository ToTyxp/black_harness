import glob, os, re, selectors, signal, subprocess, sys, time

prompt_file = sys.argv[1]
run_cwd = sys.argv[2]
sid_out_file = sys.argv[3]
gateway_py = sys.argv[4]
cmd = sys.argv[5:]

max_wall = float(os.environ.get("CODEX_MAX_WALL_SEC", "900"))
idle_limit = float(os.environ.get("CODEX_IDLE_TIMEOUT_SEC", "300"))
max_net_errs = int(os.environ.get("CODEX_MAX_NET_ERRS", "12"))
supervisor_cfg_dir = os.environ.get("CODEX_BLACKBOX_CONFIG_DIR", "")
compact_output = os.environ.pop("BBX_BRIDGE_COMPACT_OUTPUT", "") == "1"

child_env = {
    k: v
    for k, v in os.environ.items()
    if k not in ("CODEX_BLACKBOX_CONFIG_DIR", "CODEX_BLACKBOX_LOG_DIR", "CODEX_BLACKBOX_ALLOW_LOCAL_MOCK")
}

NET_ERR_PAT = re.compile(
    r"(failed to refresh available models: request timed out|"
    r"failed to connect to Responses WebSocket|"
    r"ERROR:\s*Reconnecting\.\.\.|"
    r"rmcp::transport::worker:.*Transport channel closed|"
    r"stream disconnected before completion)",
    re.I,
)
WS_ERR_PAT = re.compile(r"failed to connect to Responses WebSocket", re.I)
SESS_PAT = re.compile(r"^session id:\s*([0-9a-fA-F-]{8,})\s*$")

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

sel = selectors.DefaultSelector()
assert proc.stdout is not None and proc.stderr is not None
sel.register(proc.stdout, selectors.EVENT_READ, data="stdout")
sel.register(proc.stderr, selectors.EVENT_READ, data="stderr")

start_ts = time.monotonic()
last_progress_ts = start_ts
consec_net_errs = 0
suppressed_model_refresh = 0
ws_degrade_reported = False
session_id = os.environ.get("CODEX_INITIAL_SESSION_ID", "").strip()
rollout_path = ""
prev_rollout_size = -1
bufs = {"stdout": b"", "stderr": b""}

def kill_pg():
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    for _ in range(15):
        if proc.poll() is not None:
            return
        time.sleep(0.1)
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass

def _on_term_signal(signum, _frame):
    kill_pg()
    sys.exit(128 + signum)

signal.signal(signal.SIGTERM, _on_term_signal)
signal.signal(signal.SIGINT, _on_term_signal)

def report_ws_degraded() -> None:
    global ws_degrade_reported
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
    global rollout_path, prev_rollout_size, last_progress_ts, consec_net_errs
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
                consec_net_errs = 0
            prev_rollout_size = cur_sz
        except OSError:
            pass

def handle_line(stream_name: str, line: str) -> None:
    global last_progress_ts, consec_net_errs, suppressed_model_refresh, session_id
    stripped = line.strip()
    m_s = SESS_PAT.match(stripped)
    if m_s:
        session_id = m_s.group(1)

    if NET_ERR_PAT.search(line):
        consec_net_errs += 1
        if WS_ERR_PAT.search(line):
            report_ws_degraded()
        if "failed to refresh available models" in line:
            suppressed_model_refresh += 1
            if not compact_output and suppressed_model_refresh <= 2:
                sys.stderr.write(line)
                sys.stderr.flush()
        elif not compact_output:
            sys.stderr.write(line)
            sys.stderr.flush()
        return

    if stripped:
        consec_net_errs = 0
        last_progress_ts = time.monotonic()

    if compact_output:
        return
    target = sys.stdout if stream_name == "stdout" else sys.stderr
    target.write(line)
    target.flush()

abort_reason = ""
try:
    while sel.get_map():
        check_rollout_heartbeat()
        now = time.monotonic()
        if now - start_ts > max_wall:
            abort_reason = f"wall_clock_exceeded ({int(max_wall)}s)"
            break
        if now - last_progress_ts > idle_limit:
            abort_reason = f"idle_timeout_exceeded ({int(idle_limit)}s)"
            break
        if consec_net_errs >= max_net_errs:
            abort_reason = f"consecutive_upstream_network_errors ({consec_net_errs})"
            break

        events = sel.select(timeout=1.0)
        for key, _ in events:
            chunk = os.read(key.fileobj.fileno(), 4096)
            sname = key.data
            if not chunk:
                if bufs[sname]:
                    handle_line(sname, bufs[sname].decode("utf-8", errors="replace"))
                    bufs[sname] = b""
                sel.unregister(key.fileobj)
                continue
            bufs[sname] += chunk
            while b"\n" in bufs[sname]:
                raw_ln, bufs[sname] = bufs[sname].split(b"\n", 1)
                handle_line(sname, raw_ln.decode("utf-8", errors="replace") + "\n")
    if not abort_reason and consec_net_errs >= max_net_errs:
        abort_reason = f"consecutive_upstream_network_errors ({consec_net_errs})"
finally:
    sel.close()

if sid_out_file and session_id:
    try:
        with open(sid_out_file, "w", encoding="utf-8") as sf:
            sf.write(session_id + "\n")
    except OSError:
        pass

if abort_reason:
    kill_pg()
    proc.wait()
    sid_hint = session_id or "unknown"
    sys.stderr.write(
        f"[CODEX_UPSTREAM_TIMEOUT] Aborted codex subprocess group: phase=started reason={abort_reason} session_id={sid_hint}\n"
    )
    sys.stderr.flush()
    sys.exit(75)

rc = proc.wait()
if session_id:
    sys.stderr.write(f"[CODEX_SESSION_ID={session_id}]\n")
if not compact_output and suppressed_model_refresh > 2:
    sys.stderr.write(f"[CODEX_BRIDGE_NOTE] Suppressed {suppressed_model_refresh - 2} duplicate model-refresh timeout lines.\n")
sys.stderr.flush()
sys.exit(rc)
