#!/usr/bin/env sh
# 受控 Codex CLI 桥接器 (适配 codex-cli >= 0.170.0)
# 关键保证:
# 1. 默认启用 --ignore-user-config 与 --disable apps/unbounded_connection_retries/browser_use/computer_use + web_search="disabled"，
#    彻底隔离全局桌面端 MCP/联网搜索配置串扰；
# 2. 内置进程组挂钟超时 (CODEX_MAX_WALL_SEC) + 空闲看门狗 (CODEX_IDLE_TIMEOUT_SEC) + 连续上游网络错误熔断器 (CODEX_MAX_NET_ERRS)，
#    超时/熔断统一杀干净子进程组并以固定退出码 75 返回 [CODEX_UPSTREAM_TIMEOUT] 与可续跑 session_id；
# 3. 原生支持 resume-worker 与 resume-reviewer 按 session_id 续跑；
# 4. 运行时升档 Astra 严格按宿主登记的固定 K_SHA 写入不可降级双审账本。
#
# 子命令:
#   codex-bridge.sh probe
#   codex-bridge.sh run-worker <sol|astra> <wt_dir> <prompt_file> [out_msg_file]
#   codex-bridge.sh resume-worker <sol|astra> <session_id> <wt_dir> <prompt_file> [out_msg_file]
#   codex-bridge.sh run-reviewer <target_dir> <prompt_file> [out_msg_file]
#   codex-bridge.sh resume-reviewer <session_id> <target_dir> <prompt_file> [out_msg_file]
#   codex-bridge.sh run-plan-audit <repo_dir> <plan_file> [out_msg_file]

set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
PLUGIN_AGENTS_RULE="$SCRIPT_DIR/../../../rules/AGENTS.md"

export PATH="/opt/homebrew/bin:/usr/local/bin:$HOME/.volta/bin:$HOME/.bun/bin:$HOME/.local/bin:$HOME/Library/pnpm:$PATH"

find_codex() {
  if [ -n "${CODEX_BIN:-}" ] && [ -x "${CODEX_BIN}" ]; then
    printf '%s\n' "${CODEX_BIN}"
    return 0
  fi
  if command -v codex >/dev/null 2>&1; then
    command -v codex
    return 0
  fi
  NVM_ROOT="${NVM_DIR:-$HOME/.nvm}/versions/node"
  if [ -d "$NVM_ROOT" ]; then
    LATEST_NVM_CODEX=$(ls -1d "$NVM_ROOT"/*/bin/codex 2>/dev/null | sort -V | tail -n 1 || true)
    if [ -n "$LATEST_NVM_CODEX" ] && [ -x "$LATEST_NVM_CODEX" ]; then
      printf '%s\n' "$LATEST_NVM_CODEX"
      return 0
    fi
  fi
  for FNM_ROOT in "$HOME/Library/Application Support/fnm/node-versions" "$HOME/.local/share/fnm/node-versions"; do
    if [ -d "$FNM_ROOT" ]; then
      LATEST_FNM_CODEX=$(ls -1d "$FNM_ROOT"/*/installation/bin/codex 2>/dev/null | sort -V | tail -n 1 || true)
      if [ -n "$LATEST_FNM_CODEX" ] && [ -x "$LATEST_FNM_CODEX" ]; then
        printf '%s\n' "$LATEST_FNM_CODEX"
        return 0
      fi
    fi
  done
  return 1
}

realpath_py() {
  python3 -c 'import os, sys; print(os.path.realpath(os.path.expanduser(sys.argv[1])))' "$1"
}

is_valid_session_uuid() {
  printf '%s' "$1" | grep -Eq '^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$'
}

assert_isolated_wt_path() {
  WT_REAL="$1"
  RUNS_ROOT=$(realpath_py "$HOME/.gemini-codex-runs")
  case "$WT_REAL" in
    /tmp/*|/private/tmp/*|/var/folders/*|/private/var/folders/*)
      echo "SECURITY_DENY: 工作树路径 [$WT_REAL] 位于全局可写临时区 (/tmp)，违反隔离红线！" >&2
      exit 91
      ;;
  esac
  case "$WT_REAL" in
    "$RUNS_ROOT"/*)
      ;;
    *)
      echo "SECURITY_DENY: 工作树路径 [$WT_REAL] 必须位于独立隔离根 [$RUNS_ROOT] 下！" >&2
      exit 92
      ;;
  esac
}

record_astra_escalation_if_git_wt() {
  WT_REAL="$1"
  if git -C "$WT_REAL" rev-parse --git-common-dir >/dev/null 2>&1; then
    python3 - "$WT_REAL" <<'PY'
import datetime as dt, hashlib, json, os, subprocess, sys

wt_real = os.path.realpath(sys.argv[1])
common_raw = subprocess.check_output(["git", "-C", wt_real, "rev-parse", "--git-common-dir"], text=True).strip()
common_git = os.path.realpath(os.path.join(wt_real, common_raw))

wt_key = hashlib.sha1(wt_real.encode("utf-8")).hexdigest()
wt_meta_file = os.path.join(common_git, "gate-receipts", "worktrees", f"{wt_key}.json")

k_sha = ""
mod_id = ""
if os.path.isfile(wt_meta_file):
    try:
        m = json.load(open(wt_meta_file, encoding="utf-8"))
        k_sha = m.get("k_sha") or ""
        mod_id = m.get("module_id") or ""
    except Exception:
        pass

if not k_sha:
    k_sha = subprocess.check_output(["git", "-C", wt_real, "rev-parse", "HEAD"], text=True).strip()
if not mod_id:
    base = os.path.basename(wt_real)
    mod_id = base[3:] if base.startswith("wt-") else base

if k_sha and mod_id:
    import fcntl
    receipts_root = os.path.join(common_git, "gate-receipts")
    os.makedirs(receipts_root, exist_ok=True)
    lock_fd = os.open(os.path.join(receipts_root, ".policy.lock"), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        esc_dir = os.path.join(receipts_root, "escalations")
        os.makedirs(esc_dir, exist_ok=True)
        out = os.path.join(esc_dir, f"{k_sha}__{mod_id}.json")
        with open(out, "w", encoding="utf-8") as f:
            json.dump({
                "schema_version": 2,
                "k_sha": k_sha,
                "module_id": mod_id,
                "escalated_to": "astra",
                "required_policy": "dual-judge",
                "recorded_at": dt.datetime.now(dt.timezone.utc).isoformat(),
            }, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)
PY
  fi
}

dir_tree_snapshot() {
  python3 - "$1" <<'PY'
import hashlib, os, sys
root = sys.argv[1]
h = hashlib.sha256()
for dirpath, dirnames, filenames in os.walk(root):
    dirnames[:] = sorted(d for d in dirnames if d != ".git")
    for fn in sorted(filenames):
        p = os.path.join(dirpath, fn)
        st = os.lstat(p)
        rel = os.path.relpath(p, root)
        if os.path.islink(p):
            h.update(f"L:{rel}:{os.readlink(p)}\n".encode("utf-8", errors="surrogateescape"))
        else:
            h.update(f"F:{rel}:{st.st_size}:{st.st_mtime_ns}\n".encode("utf-8", errors="surrogateescape"))
print(h.hexdigest())
PY
}

assert_outfile_outside_target() {
  TARGET_REAL="$1"
  OUT_FILE="${2:-}"
  [ -n "$OUT_FILE" ] || return 0
  python3 - "$TARGET_REAL" "$OUT_FILE" <<'PY'
import os, sys
target_real = os.path.realpath(sys.argv[1])
out_real = os.path.realpath(os.path.expanduser(sys.argv[2]))
if out_real == target_real or out_real.startswith(target_real + os.sep):
    sys.stderr.write(f"Error: out_msg_file ({out_real}) 不得位于被审只读目录 ({target_real}) 内部！\n")
    sys.exit(64)
PY
}

run_codex_supervised() {
  PROMPT_INPUT_FILE="$1"
  RUN_CWD="$2"
  shift 2
  python3 -B - "$PROMPT_INPUT_FILE" "$RUN_CWD" "$CODEX_EXE" "$@" <<'PY'
import glob, os, re, selectors, signal, subprocess, sys, time

prompt_file = sys.argv[1]
run_cwd = sys.argv[2]
cmd = sys.argv[3:]

max_wall = float(os.environ.get("CODEX_MAX_WALL_SEC", "900"))
idle_limit = float(os.environ.get("CODEX_IDLE_TIMEOUT_SEC", "300"))
max_net_errs = int(os.environ.get("CODEX_MAX_NET_ERRS", "12"))

NET_ERR_PAT = re.compile(
    r"(failed to refresh available models: request timed out|"
    r"failed to connect to Responses WebSocket|"
    r"ERROR:\s*Reconnecting\.\.\.|"
    r"rmcp::transport::worker:.*Transport channel closed|"
    r"stream disconnected before completion)",
    re.I,
)
SESS_PAT = re.compile(r"^session id:\s*([0-9a-fA-F-]{8,})\s*$")

with open(prompt_file, "rb") as stdin_f:
    proc = subprocess.Popen(
        cmd,
        cwd=run_cwd,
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

def check_rollout_heartbeat() -> None:
    """Detect encrypted reasoning / token_count progress written to ~/.codex/sessions rollout JSONL when stdout is silent."""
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
        if "failed to refresh available models" in line:
            suppressed_model_refresh += 1
            if suppressed_model_refresh <= 2:
                sys.stderr.write(line)
                sys.stderr.flush()
        else:
            sys.stderr.write(line)
            sys.stderr.flush()
        return

    # Real non-network-error output resets consecutive error & idle counters
    if stripped:
        consec_net_errs = 0
        last_progress_ts = time.monotonic()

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

if abort_reason:
    kill_pg()
    proc.wait()
    sid_hint = session_id or "unknown"
    sys.stderr.write(
        f"[CODEX_UPSTREAM_TIMEOUT] Aborted codex subprocess group: reason={abort_reason} session_id={sid_hint}\n"
    )
    sys.stderr.flush()
    sys.exit(75)

rc = proc.wait()
if session_id:
    sys.stderr.write(f"[CODEX_SESSION_ID={session_id}]\n")
if suppressed_model_refresh > 2:
    sys.stderr.write(f"[CODEX_BRIDGE_NOTE] Suppressed {suppressed_model_refresh - 2} duplicate model-refresh timeout lines.\n")
sys.stderr.flush()
sys.exit(rc)
PY
}

print_latest_session_hint() {
  SESS_ROOT="${CODEX_HOME:-$HOME/.codex}/sessions"
  if [ -d "$SESS_ROOT" ]; then
    LATEST_ROLLOUT=$(find "$SESS_ROOT" -type f -name 'rollout-*.jsonl' 2>/dev/null | sort | tail -n 1 || true)
    if [ -n "$LATEST_ROLLOUT" ]; then
      echo "[DIAGNOSTIC_ROLLOUT=$LATEST_ROLLOUT]" >&2
    fi
  fi
}

require_codex_exe() {
  CODEX_EXE=$(find_codex || true)
  if [ -z "$CODEX_EXE" ]; then
    echo "Error: 未在 PATH / nvm / Homebrew / Volta / fnm 中找到 codex CLI。" >&2
    exit 127
  fi
  CODEX_DIR=$(dirname "$CODEX_EXE")
  export PATH="$CODEX_DIR:$PATH"
}

MODE="${1:-}"
SOL_MODEL="${CODEX_SOL_MODEL:-gpt-6.2-sol}"
ASTRA_MODEL="${CODEX_ASTRA_MODEL:-gpt-6.2-astra}"

case "$MODE" in
  probe)
    require_codex_exe
    "$CODEX_EXE" --version
    "$CODEX_EXE" -a never exec --help >/dev/null
    echo "PROBE_OK: codex=$CODEX_EXE"
    ;;

  run-worker|resume-worker)
    if [ "$MODE" = "run-worker" ]; then
      TIER="${2:-}"
      SESSION_ID=""
      WT_DIR="${3:-}"
      PROMPT_FILE="${4:-}"
      OUT_FILE="${5:-}"
      [ -n "$TIER" ] && [ -d "$WT_DIR" ] && [ -f "$PROMPT_FILE" ] || {
        echo "Usage: $0 run-worker <sol|astra> <wt_dir> <prompt_file> [out_msg_file]" >&2
        exit 64
      }
    else
      TIER="${2:-}"
      SESSION_ID="${3:-}"
      WT_DIR="${4:-}"
      PROMPT_FILE="${5:-}"
      OUT_FILE="${6:-}"
      [ -n "$TIER" ] && is_valid_session_uuid "$SESSION_ID" && [ -d "$WT_DIR" ] && [ -f "$PROMPT_FILE" ] || {
        echo "Usage: $0 resume-worker <sol|astra> <uuid_session_id> <wt_dir> <prompt_file> [out_msg_file]" >&2
        exit 64
      }
    fi

    WT_REAL=$(realpath_py "$WT_DIR")
    assert_isolated_wt_path "$WT_REAL"
    require_codex_exe
    mkdir -p "$WT_REAL/.task-tmp"
    export TMPDIR="$WT_REAL/.task-tmp"
    export PYTHONDONTWRITEBYTECODE=1

    EFFECTIVE_PROMPT="$PROMPT_FILE"
    if [ "$MODE" = "run-worker" ] && [ ! -f "$WT_REAL/AGENTS.md" ] && [ -f "$PLUGIN_AGENTS_RULE" ]; then
      EFFECTIVE_PROMPT="$WT_REAL/.task-tmp/effective_prompt.md"
      {
        cat "$PLUGIN_AGENTS_RULE"
        printf '\n\n---\n\n'
        cat "$PROMPT_FILE"
      } > "$EFFECTIVE_PROMPT"
    fi

    if [ "$MODE" = "run-worker" ]; then
      set -- -a never exec --ignore-user-config --skip-git-repo-check \
        --disable apps --disable unbounded_connection_retries --disable browser_use --disable computer_use \
        --cd "$WT_REAL" --sandbox workspace-write \
        -c 'approval_policy="never"' \
        -c 'web_search="disabled"' \
        -c model_context_window=1000000 \
        -c model_auto_compact_token_limit=900000
    else
      set -- -a never exec resume --ignore-user-config --skip-git-repo-check \
        --disable apps --disable unbounded_connection_retries --disable browser_use --disable computer_use \
        -c 'sandbox_mode="workspace-write"' \
        -c 'approval_policy="never"' \
        -c 'web_search="disabled"' \
        -c model_context_window=1000000 \
        -c model_auto_compact_token_limit=900000
    fi

    case "$TIER" in
      sol)
        set -- "$@" -m "$SOL_MODEL" \
          -c 'model_reasoning_effort="xhigh"' \
          -c 'service_tier="ultrafast"' \
          -c 'features.ultrafast_mode=true'
        ;;
      astra)
        echo "[PLUGIN_EVENT:ASTRA_ESCALATION] target=$WT_REAL" >&2
        record_astra_escalation_if_git_wt "$WT_REAL"
        set -- "$@" -m "$ASTRA_MODEL" \
          -c 'model_reasoning_effort="max"'
        ;;
      *)
        echo "Error: 未知编码档位 '$TIER' (仅支持 sol 或 astra)" >&2
        exit 64
        ;;
    esac

    if [ -n "$OUT_FILE" ]; then
      set -- "$@" -o "$OUT_FILE"
    fi
    if [ -n "$SESSION_ID" ]; then
      export CODEX_INITIAL_SESSION_ID="$SESSION_ID"
      set -- "$@" "$SESSION_ID" -
    else
      export CODEX_INITIAL_SESSION_ID=""
      set -- "$@" -
    fi

    set +e
    run_codex_supervised "$EFFECTIVE_PROMPT" "$WT_REAL" "$@"
    RC=$?
    set -e
    print_latest_session_hint
    exit "$RC"
    ;;

  run-reviewer|resume-reviewer)
    if [ "$MODE" = "run-reviewer" ]; then
      SESSION_ID=""
      TARGET_DIR="${2:-}"
      PROMPT_FILE="${3:-}"
      OUT_FILE="${4:-}"
      [ -d "$TARGET_DIR" ] && [ -f "$PROMPT_FILE" ] || {
        echo "Usage: $0 run-reviewer <target_dir> <prompt_file> [out_msg_file]" >&2
        exit 64
      }
    else
      SESSION_ID="${2:-}"
      TARGET_DIR="${3:-}"
      PROMPT_FILE="${4:-}"
      OUT_FILE="${5:-}"
      is_valid_session_uuid "$SESSION_ID" && [ -d "$TARGET_DIR" ] && [ -f "$PROMPT_FILE" ] || {
        echo "Usage: $0 resume-reviewer <uuid_session_id> <target_dir> <prompt_file> [out_msg_file]" >&2
        exit 64
      }
    fi

    require_codex_exe
    TARGET_REAL=$(realpath_py "$TARGET_DIR")
    assert_outfile_outside_target "$TARGET_REAL" "$OUT_FILE"

    "$CODEX_EXE" -a never exec --sandbox read-only --help >/dev/null 2>&1 || {
      echo "REVIEW_BLOCKED: 当前 codex CLI 不支持受控只读参数" >&2
      exit 77
    }
    SNAP_BEFORE=$(dir_tree_snapshot "$TARGET_REAL")

    if [ "$MODE" = "run-reviewer" ]; then
      set -- -a never exec --ignore-user-config --skip-git-repo-check \
        --disable apps --disable unbounded_connection_retries --disable browser_use --disable computer_use \
        --cd "$TARGET_REAL" --sandbox read-only \
        -c 'approval_policy="never"' \
        -c 'web_search="disabled"' \
        -m "$ASTRA_MODEL" \
        -c model_context_window=1000000 \
        -c model_auto_compact_token_limit=900000 \
        -c 'model_reasoning_effort="xhigh"'
      if [ -n "$OUT_FILE" ]; then
        set -- "$@" -o "$OUT_FILE"
      fi
      export CODEX_INITIAL_SESSION_ID=""
      set -- "$@" -
    else
      set -- -a never exec resume --ignore-user-config --skip-git-repo-check \
        --disable apps --disable unbounded_connection_retries --disable browser_use --disable computer_use \
        -c 'sandbox_mode="read-only"' \
        -c 'approval_policy="never"' \
        -c 'web_search="disabled"' \
        -m "$ASTRA_MODEL" \
        -c model_context_window=1000000 \
        -c model_auto_compact_token_limit=900000 \
        -c 'model_reasoning_effort="xhigh"'
      if [ -n "$OUT_FILE" ]; then
        set -- "$@" -o "$OUT_FILE"
      fi
      export CODEX_INITIAL_SESSION_ID="$SESSION_ID"
      set -- "$@" "$SESSION_ID" -
    fi

    set +e
    run_codex_supervised "$PROMPT_FILE" "$TARGET_REAL" "$@"
    RC=$?
    set -e

    SNAP_AFTER=$(dir_tree_snapshot "$TARGET_REAL")
    if [ "$SNAP_BEFORE" != "$SNAP_AFTER" ]; then
      echo "REVIEW_BLOCKED: 只读评审期间检测到目录状态变化，判定隔离失效！" >&2
      exit 78
    fi
    exit "$RC"
    ;;

  run-plan-audit)
    REPO_DIR="${2:-}"
    PLAN_FILE="${3:-}"
    OUT_FILE="${4:-}"
    [ -d "$REPO_DIR" ] && [ -f "$PLAN_FILE" ] || {
      echo "Usage: $0 run-plan-audit <repo_dir> <plan_file> [out_msg_file]" >&2
      exit 64
    }
    require_codex_exe
    REPO_REAL=$(realpath_py "$REPO_DIR")
    assert_outfile_outside_target "$REPO_REAL" "$OUT_FILE"
    PROMPT_TMP=$(mktemp "${TMPDIR:-/tmp}/plan_audit_prompt.XXXXXX")
    trap 'rm -f "$PROMPT_TMP"' EXIT INT TERM
    {
      printf '%s\n\n' "请以系统工程与安全边界终审视角审查以下实施计划，仅聚焦会导致事故或契约失效的 P0/P1 阻断性问题，给出具体行号、触发路径与最小修正建议（忽略非阻断的 P2 措辞细节）："
      cat "$PLAN_FILE"
    } > "$PROMPT_TMP"

    set -- -a never exec --ignore-user-config --skip-git-repo-check \
      --disable apps --disable unbounded_connection_retries --disable browser_use --disable computer_use \
      --cd "$REPO_REAL" --sandbox read-only \
      -c 'approval_policy="never"' \
      -c 'web_search="disabled"' \
      -m "$ASTRA_MODEL" \
      -c model_context_window=1000000 \
      -c model_auto_compact_token_limit=900000 \
      -c 'model_reasoning_effort="max"'
    if [ -n "$OUT_FILE" ]; then
      set -- "$@" -o "$OUT_FILE"
    fi
    set -- "$@" -
    run_codex_supervised "$PROMPT_TMP" "$REPO_REAL" "$@"
    ;;

  *)
    echo "Usage: $0 {probe|run-worker|resume-worker|run-reviewer|resume-reviewer|run-plan-audit} ..." >&2
    exit 64
    ;;
esac
