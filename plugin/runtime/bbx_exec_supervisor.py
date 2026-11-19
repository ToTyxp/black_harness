#!/usr/bin/env python3
"""Supervise a single Codex CLI invocation and its upstream watchdog."""

import glob, json, os, re, selectors, signal, subprocess, sys, time
from pathlib import Path

from bbx_pool_home import child_environment, write_json

prompt_file = sys.argv[1]
run_cwd = sys.argv[2]
sid_out_file = sys.argv[3]
gateway_py = sys.argv[4]
cmd = sys.argv[5:]

max_wall = float(os.environ.get("CODEX_MAX_WALL_SEC", "900"))
idle_limit = float(os.environ.get("CODEX_IDLE_TIMEOUT_SEC", "300"))
max_net_errs = int(os.environ.get("CODEX_MAX_NET_ERRS", "12"))
supervisor_cfg_dir = os.environ.get("CODEX_BLACKBOX_CONFIG_DIR", "")

metrics_path = Path(os.environ["BBX_FALLBACK_METRICS"])
child_env = child_environment(Path(os.environ["CODEX_HOME"]))
output_bytes = 0
output_tokens = 0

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

def handle_line(stream_name: str, line: str, size: int) -> None:
    global last_progress_ts, consec_net_errs, session_id, output_bytes, output_tokens
    output_bytes += size
    if stream_name == "stdout":
        try:
            event = json.loads(line)
        except ValueError:
            event = {}
        if isinstance(event, dict) and event.get("type") == "thread.started":
            session_id = event.get("thread_id") or session_id
        elif isinstance(event, dict) and event.get("type") == "turn.completed":
            output_tokens = (event.get("usage") or {}).get("output_tokens", 0)
    elif match := SESS_PAT.match(line.strip()):
        session_id = match.group(1)

    if NET_ERR_PAT.search(line):
        consec_net_errs += 1
        if WS_ERR_PAT.search(line):
            report_ws_degraded()
        return
    if line.strip():
        consec_net_errs = 0
        last_progress_ts = time.monotonic()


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
                    handle_line(sname, bufs[sname].decode("utf-8", errors="replace"), len(bufs[sname]))
                    bufs[sname] = b""
                sel.unregister(key.fileobj)
                continue
            bufs[sname] += chunk
            while b"\n" in bufs[sname]:
                raw_ln, bufs[sname] = bufs[sname].split(b"\n", 1)
                handle_line(sname, raw_ln.decode("utf-8", errors="replace") + "\n", len(raw_ln) + 1)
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

check_rollout_heartbeat()
elapsed = time.monotonic() - start_ts
write_json(metrics_path, {
    "output_tokens": output_tokens,
    "tok_per_sec": round(output_tokens / max(elapsed, 0.001), 2),
    "suppressed_output_bytes": output_bytes,
    "rollout": rollout_path,
})

if abort_reason:
    kill_pg()
    proc.wait()
    sys.exit(75)

sys.exit(proc.wait())
