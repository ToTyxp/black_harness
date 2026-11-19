#!/usr/bin/env sh
# 受控 Codex CLI 桥接器 (V7.0 · 适配 codex-cli >= 0.170.0 + 本机新/澳双口智能网关 + 强类型信封协议)
# 关键保证:
# 1. 顶层注入 --no-daemon，并在 exec/resume 注入 --ignore-user-config 与反卡死参数组合；
# 2. 5s 单调时钟预算强验本机网关 bridge 口 (SG/AU 出口围栏 + WSS 可达性)，零篡改宿主 ~/.codex/.env；
# 3. 强验宿主外置 wt-index 与宿主 common_git/gate-receipts/worktrees 双重登记（防伪造自包含 .git），
#    Astra 升档直接写回宿主外置账本，单克隆排他尝试锁防并发串单；
# 4. 支持 bbx.dispatch.v1 JSON 派工单（独立编码员提示词置顶 + 冻结 BASE_SHA:path 校验）
#    与原生 --output-schema + 工作树外宿主私有临时 -o 原子接收回执。
#
# 子命令:
#   codex-bridge.sh probe
#   codex-bridge.sh run-worker <sol|astra> <wt_dir> <prompt_or_dispatch_file> [out_msg_file]
#   codex-bridge.sh resume-worker <sol|astra> <session_id> <wt_dir> <prompt_or_dispatch_file> [out_msg_file]
#   codex-bridge.sh run-reviewer <target_dir> <prompt_file> [out_msg_file]
#   codex-bridge.sh resume-reviewer <session_id> <target_dir> <prompt_file> [out_msg_file]
#   codex-bridge.sh run-plan-audit <repo_dir> <plan_file> [out_msg_file]

set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
PLUGIN_ROOT=$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd)
PLUGIN_AGENTS_RULE="$PLUGIN_ROOT/runtime/prompts/WORKER_AGENTS.md"
PLUGIN_REVIEWER_PROMPT="$PLUGIN_ROOT/runtime/prompts/REVIEWER_PROMPT.md"
GATEWAY_PY="$PLUGIN_ROOT/scripts/codex_net_gateway.py"
SCHEMA_PY="$PLUGIN_ROOT/scripts/bbx_schema.py"
RECEIPT_SCHEMA="$PLUGIN_ROOT/schemas/receipt.schema.json"
WORKTREE_SH="$SCRIPT_DIR/worktree.sh"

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

resolve_verified_wt_meta() {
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

  python3 -B - "$WT_REAL" "$SCHEMA_PY" <<'PY'
import hashlib, importlib.util, json, os, subprocess, sys

wt_real, schema_py = sys.argv[1:3]
if os.path.islink(wt_real) or not os.path.isdir(wt_real):
    sys.stderr.write(f"SECURITY_DENY: 工作树路径 [{wt_real}] 不是合法的真实目录！\n")
    sys.exit(93)

spec = importlib.util.spec_from_file_location("bbx_schema", schema_py)
bbx_schema = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bbx_schema)

wt_key = hashlib.sha1(wt_real.encode("utf-8")).hexdigest()
idx_file = os.path.join(bbx_schema.get_config_dir(), "wt-index", f"{wt_key}.json")

common_git = ""
if os.path.isfile(idx_file):
    try:
        idx_meta = json.load(open(idx_file, encoding="utf-8"))
        common_git = os.path.realpath(str(idx_meta.get("common_git") or ""))
    except Exception:
        common_git = ""

if not common_git:
    # Legacy linked-worktree fallback: ONLY accepted if common_git resides strictly OUTSIDE wt_real!
    try:
        top_raw = subprocess.check_output(["git", "-C", wt_real, "rev-parse", "--show-toplevel"], stderr=subprocess.DEVNULL, text=True).strip()
        common_raw = subprocess.check_output(["git", "-C", wt_real, "rev-parse", "--git-common-dir"], stderr=subprocess.DEVNULL, text=True).strip()
    except subprocess.CalledProcessError:
        sys.stderr.write(f"SECURITY_DENY: 未找到受管隔离克隆索引且 [{wt_real}] 非合法工作树！\n")
        sys.exit(93)
    if os.path.realpath(top_raw) != wt_real:
        sys.stderr.write(f"SECURITY_DENY: 工作树顶层与目标路径不一致！\n")
        sys.exit(93)
    cand_cg = os.path.realpath(os.path.join(wt_real, common_raw))
    if cand_cg == wt_real or cand_cg.startswith(wt_real + os.sep):
        sys.stderr.write(f"SECURITY_DENY: 自包含目录 [{wt_real}] 无宿主受管注册，禁止伪造登记！\n")
        sys.exit(93)
    common_git = cand_cg

if common_git == wt_real or common_git.startswith(wt_real + os.sep) or not os.path.isdir(common_git):
    sys.stderr.write(f"SECURITY_DENY: 宿主 common_git ({common_git}) 非法或位于工作树内部！\n")
    sys.exit(93)

meta_file = os.path.join(common_git, "gate-receipts", "worktrees", f"{wt_key}.json")
if not os.path.isfile(meta_file):
    sys.stderr.write(f"SECURITY_DENY: 未找到宿主受管工作树创建登记 ({meta_file})！\n")
    sys.exit(93)
try:
    meta = json.load(open(meta_file, encoding="utf-8"))
except Exception:
    sys.stderr.write(f"SECURITY_DENY: 工作树登记文件损坏 ({meta_file})！\n")
    sys.exit(93)
if meta.get("wt_real") != wt_real:
    sys.stderr.write(f"SECURITY_DENY: 工作树登记路径 ({meta.get('wt_real')}) 与 [{wt_real}] 不匹配！\n")
    sys.exit(93)
meta["common_git"] = common_git
meta["meta_file"] = meta_file
meta["idx_file"] = idx_file
print(json.dumps(meta))
PY
}

ensure_safe_task_tmp() {
  WT_REAL="$1"
  python3 -B - "$WT_REAL" <<'PY'
import os, stat, sys

wt_real = os.path.realpath(sys.argv[1])
task_tmp = os.path.join(wt_real, ".task-tmp")
if os.path.islink(task_tmp):
    sys.stderr.write(f"SECURITY_DENY: .task-tmp 严禁为符号链接 ({task_tmp})！\n")
    sys.exit(94)
os.makedirs(task_tmp, mode=0o700, exist_ok=True)
st = os.lstat(task_tmp)
if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
    sys.stderr.write(f"SECURITY_DENY: .task-tmp 归属或文件类型异常 ({task_tmp})！\n")
    sys.exit(94)
os.chmod(task_tmp, 0o700)
print(task_tmp)
PY
}

build_effective_worker_prompt() {
  OUT_PROMPT_DIR="$1"
  RULE_FILE="$2"
  USER_INPUT_FILE="$3"
  IS_DISPATCH_JSON="$4"
  IS_RESUME="$5"
  python3 -B - "$OUT_PROMPT_DIR" "$RULE_FILE" "$USER_INPUT_FILE" "$IS_DISPATCH_JSON" "$IS_RESUME" <<'PY'
import json, os, tempfile, sys

out_dir, rule_p, user_p, is_json, is_resume = sys.argv[1:6]
fd, out_p = tempfile.mkstemp(prefix="eff_prompt_", suffix=".md", dir=out_dir)
with os.fdopen(fd, "wb") as f:
    os.fchmod(f.fileno(), 0o600)
    # Keep the static worker prompt at byte 0 on initial runs.
    if is_resume != "1":
        with open(rule_p, "rb") as rf:
            f.write(rf.read())
        f.write(b"\n\n---\n\n")
    if is_json == "1":
        disp = json.load(open(user_p, encoding="utf-8"))
        header = (
            "## BBX V7 Structured Task Envelope (bbx.dispatch.v1)\n"
            "- Read referenced files directly from repository paths in `context_refs`.\n"
            "- Record atomic progress commits in this single sprint via `./.task-tmp/bbx-step-git add ...` and `./.task-tmp/bbx-step-git commit ...`.\n"
            "- Output ONLY a valid JSON object conforming strictly to `bbx.receipt.v1`.\n\n```json\n"
        )
        f.write(header.encode("utf-8"))
        f.write(json.dumps(disp, ensure_ascii=False, indent=2).encode("utf-8"))
        f.write(b"\n```\n")
    else:
        with open(user_p, "rb") as uf:
            f.write(uf.read())
print(out_p)
PY
}

prepare_gateway_and_codex_home() {
  PREFLIGHT_SID="${1:-none}"
  [ -n "$PREFLIGHT_SID" ] || PREFLIGHT_SID="none"
  BUDGET_MS="${CODEX_GATEWAY_BUDGET_MS:-8000}"

  set +e
  GW_OUT=$(python3 -B "$GATEWAY_PY" ensure-running --budget-ms "$BUDGET_MS" --require-ready-port bridge 2>&1)
  GW_RC=$?
  set -e
  if [ "$GW_RC" -ne 0 ]; then
    REASON=$(printf '%s' "$GW_OUT" | python3 -c 'import json,sys
raw=sys.stdin.read().strip()
try:
    d=json.loads(raw.splitlines()[-1])
    print(d.get("error_code") or "gateway_preflight_failed")
except Exception:
    print("gateway_preflight_failed")' 2>/dev/null || echo "gateway_preflight_failed")
    echo "[CODEX_UPSTREAM_TIMEOUT] Aborted before session start: phase=preflight reason=$REASON session_id=$PREFLIGHT_SID" >&2
    exit 75
  fi

  BRIDGE_SETUP=$(python3 -B - "${CODEX_HOME:-}" "$GW_OUT" "$GATEWAY_PY" <<'PY'
import hashlib, json, os, shutil, stat, subprocess, tempfile, sys
from pathlib import Path

raw_source_home, gw_raw, gw_py = sys.argv[1:4]
gw_dir_parent = os.path.dirname(os.path.realpath(gw_py))
if gw_dir_parent not in sys.path:
    sys.path.insert(0, gw_dir_parent)
import codex_net_gateway as cgw

gw_info = json.loads(gw_raw)
bind_host = str(gw_info["bind_host"])
bridge_port = int(gw_info["bridge_port"])
desktop_port = int(gw_info["desktop_port"])
desktop_mode = str(gw_info.get("desktop_mode", "auto"))

src_home = Path(os.path.realpath(os.path.expanduser(raw_source_home or "~/.codex")))
src_home.mkdir(mode=0o700, parents=True, exist_ok=True)
(src_home / "sessions").mkdir(mode=0o700, parents=True, exist_ok=True)

expected_bridge_env = cgw.clean_gateway_proxy_env(bind_host, bridge_port)
expected_desk_env = cgw.clean_gateway_proxy_env(bind_host, desktop_port)

def _env_matches_gateway(env_file: Path) -> bool:
    if not env_file.is_file() or env_file.is_symlink():
        return False
    try:
        kv = {}
        for ln in env_file.read_text(encoding="utf-8").splitlines():
            s = ln.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, v = s.split("=", 1)
            kv[k.strip()] = v.strip().strip("'\"")
        if all(kv.get(k) == expected_bridge_env[k] for k in expected_bridge_env):
            return True
        if desktop_mode == "auto" and all(kv.get(k) == expected_desk_env[k] for k in expected_desk_env):
            return True
    except Exception:
        pass
    return False

has_file_auth = (src_home / "auth.json").is_file()
if _env_matches_gateway(src_home / ".env"):
    print(json.dumps({"codex_home": str(src_home), "force_file_auth": False}))
    sys.exit(0)

if not has_file_auth and sys.platform == "darwin":
    kc = subprocess.run(
        ["/usr/bin/security", "find-generic-password", "-s", "Codex Auth"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    if kc.returncode == 0 and raw_source_home == "":
        sys.stderr.write(
            "KEYCHAIN_GATEWAY_UNBOUND: 检测到纯 Keychain 登录且 ~/.codex/.env 尚未绑定智能网关；"
            "请先用 Codex Proxy Switcher 绑定网关以免切换 CODEX_HOME 导致掉登录。\n"
        )
        sys.exit(76)

gw_ctl_dir = cgw.resolve_gateway_dir()
homes_root = gw_ctl_dir.parent / "bridge-homes"
homes_root.mkdir(mode=0o700, parents=True, exist_ok=True)
os.chmod(homes_root, 0o700)

home_key = hashlib.sha256(str(src_home).encode("utf-8")).hexdigest()[:16]
overlay = homes_root / home_key
if overlay.is_symlink():
    sys.exit(94)
overlay.mkdir(mode=0o700, parents=True, exist_ok=True)
os.chmod(overlay, 0o700)
(overlay / "source_home.txt").write_text(str(src_home) + "\n", encoding="utf-8")

for name in ("sessions", "auth.json", "config.toml", "version.json", "skills", "memories"):
    src_item = src_home / name
    dst_item = overlay / name
    if src_item.exists():
        if dst_item.is_symlink():
            if os.readlink(dst_item) == str(src_item):
                continue
            dst_item.unlink()
        elif dst_item.exists():
            if dst_item.is_dir():
                shutil.rmtree(dst_item)
            else:
                dst_item.unlink()
        dst_item.symlink_to(src_item)
    elif dst_item.is_symlink():
        dst_item.unlink()

src_mc = src_home / "models_cache.json"
dst_mc = overlay / "models_cache.json"
if src_mc.is_file():
    try:
        if not dst_mc.is_file() or src_mc.stat().st_mtime > dst_mc.stat().st_mtime:
            fd_mc, tmp_mc = tempfile.mkstemp(prefix=".mc-", dir=str(overlay))
            os.close(fd_mc)
            shutil.copy2(src_mc, tmp_mc)
            os.chmod(tmp_mc, 0o600)
            os.replace(tmp_mc, dst_mc)
    except OSError:
        pass

env_lines = ["# Managed by codex-blackbox bridge overlay"] + [
    f"{k}={v}" for k, v in expected_bridge_env.items()
]
fd_e, tmp_e = tempfile.mkstemp(prefix=".env-", dir=str(overlay))
with os.fdopen(fd_e, "wb") as f:
    os.fchmod(f.fileno(), 0o600)
    f.write(("\n".join(env_lines) + "\n").encode("utf-8"))
    f.flush()
    os.fsync(f.fileno())
os.replace(tmp_e, overlay / ".env")

print(json.dumps({"codex_home": str(overlay), "force_file_auth": bool(has_file_auth)}))
PY
)
  EFFECTIVE_CODEX_HOME=$(printf '%s' "$BRIDGE_SETUP" | python3 -c 'import json,sys; print(json.load(sys.stdin)["codex_home"])')
  FORCE_FILE_AUTH=$(printf '%s' "$BRIDGE_SETUP" | python3 -c 'import json,sys; print("1" if json.load(sys.stdin)["force_file_auth"] else "0")')
  export CODEX_HOME="$EFFECTIVE_CODEX_HOME"
}

record_astra_escalation_external() {
  WT_META_JSON="$1"
  python3 -B - "$WT_META_JSON" <<'PY'
import datetime as dt, fcntl, json, os, sys

meta = json.loads(sys.argv[1])
common_git = meta.get("common_git") or ""
k_sha = meta.get("k_sha") or ""
mod_id = meta.get("module_id") or ""
if common_git and os.path.isdir(common_git) and k_sha and mod_id:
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
  SID_CAPTURE_FILE="${3:-}"
  shift 3
  python3 -B - "$PROMPT_INPUT_FILE" "$RUN_CWD" "$SID_CAPTURE_FILE" "$GATEWAY_PY" "$CODEX_EXE" "$@" <<'PY'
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
            if suppressed_model_refresh <= 2:
                sys.stderr.write(line)
                sys.stderr.flush()
        else:
            sys.stderr.write(line)
            sys.stderr.flush()
        return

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

verify_modern_cli_layout() {
  SUB_TARGET="$1"
  if [ "$SUB_TARGET" = "resume" ]; then
    "$CODEX_EXE" --no-daemon -a never exec resume --ignore-user-config --skip-git-repo-check \
      --disable plugins --disable remote_plugin --disable system_proxy_fallback --help >/dev/null 2>&1 || {
      echo "CLI_INCOMPATIBLE: 当前 codex CLI ($CODEX_EXE) 不支持顶层 --no-daemon 或受控 exec resume 参数布局！" >&2
      exit 77
    }
  else
    "$CODEX_EXE" --no-daemon -a never exec --ignore-user-config --skip-git-repo-check \
      --disable plugins --disable remote_plugin --disable system_proxy_fallback --help >/dev/null 2>&1 || {
      echo "CLI_INCOMPATIBLE: 当前 codex CLI ($CODEX_EXE) 不支持顶层 --no-daemon 或受控 exec 参数布局！" >&2
      exit 77
    }
  fi
}

MODE="${1:-}"
SOL_MODEL="${CODEX_SOL_MODEL:-gpt-6.2-sol}"
ASTRA_MODEL="${CODEX_ASTRA_MODEL:-gpt-6.2-astra}"
FORCE_FILE_AUTH="0"

case "$MODE" in
  probe)
    require_codex_exe
    "$CODEX_EXE" --version
    verify_modern_cli_layout "exec"
    GW_PROBE=$(python3 -B "$GATEWAY_PY" ensure-running --budget-ms "${CODEX_GATEWAY_BUDGET_MS:-8000}" --require-ready-port bridge)
    GW_SUM=$(printf '%s' "$GW_PROBE" | python3 -c 'import json,sys; d=json.load(sys.stdin); bp=d.get("bridge_port"); sb=d.get("selected_bridge"); al=",".join(d.get("allow_countries",[])); print(f"bridge_port={bp} selected={sb} allow={al}")')
    echo "PROBE_OK: codex=$CODEX_EXE gateway=($GW_SUM)"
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
    WT_META_JSON=$(resolve_verified_wt_meta "$WT_REAL")
    require_codex_exe

    # Keep the validated dispatch, assembled prompt and raw receipt outside the worker clone.
    HOST_RUN_TMP=$(mktemp -d "${TMPDIR_HOST:-/tmp}/bbx-bridge-priv.XXXXXX")
    cleanup_worker_tmp() {
      rm -rf "$HOST_RUN_TMP"
    }
    trap cleanup_worker_tmp EXIT INT TERM
    chmod 700 "$HOST_RUN_TMP"
    VALIDATED_DISPATCH="$HOST_RUN_TMP/dispatch.json"

    # Validate session binding & optional bbx.dispatch.v1 envelope BEFORE preflight/execution
    IS_DISPATCH_JSON="0"
    case "$PROMPT_FILE" in
      *.json) IS_DISPATCH_JSON="1" ;;
    esac

    python3 -B - "$WT_META_JSON" "$MODE" "$SESSION_ID" "$PROMPT_FILE" "$IS_DISPATCH_JSON" "$SCHEMA_PY" "$VALIDATED_DISPATCH" <<'PY'
import importlib.util, json, os, sys

meta = json.loads(sys.argv[1])
mode, cli_sid, prompt_file, is_json, schema_py, validated_path = sys.argv[2:8]
spec = importlib.util.spec_from_file_location("bbx_schema", schema_py)
bbx_schema = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bbx_schema)

bound_sid = meta.get("codex_session_id")
if mode == "resume-worker" and bound_sid and bound_sid.lower() != cli_sid.lower():
    sys.stderr.write(
        f"SESSION_HIJACK_DENY: 传入 session_id ({cli_sid}) 与该工作树绑定的会话 ({bound_sid}) 不匹配！\n"
    )
    sys.exit(64)

if is_json == "1":
    raw_disp = json.load(open(prompt_file, encoding="utf-8"))
    try:
        disp = bbx_schema.validate_dispatch_envelope(
            raw_disp,
            repo_dir=meta.get("repo_real") or "",
            expected_session_id=(bound_sid or cli_sid or None) if mode == "resume-worker" else None,
        )
    except bbx_schema.SchemaError as exc:
        sys.stderr.write(f"{exc.code}: {exc.message}\n")
        sys.exit(exc.exit_code)
    if mode == "run-worker" and disp["kind"] != "initial":
        sys.stderr.write("DISPATCH_KIND_MISMATCH: run-worker requires dispatch kind='initial'\n")
        sys.exit(64)
    if mode == "resume-worker" and disp["kind"] not in ("review_delta", "continuation"):
        sys.stderr.write("DISPATCH_KIND_MISMATCH: resume-worker requires 'review_delta' or 'continuation'\n")
        sys.exit(64)
    if disp["module_id"] != meta.get("module_id") or disp["base_sha"] != meta.get("k_sha"):
        sys.stderr.write("DISPATCH_META_MISMATCH: dispatch module_id or base_sha does not match registered clone!\n")
        sys.exit(64)
    exp_head = meta.get("expected_head_sha") or meta.get("k_sha")
    if disp["expected_head_sha"] != exp_head:
        sys.stderr.write(
            f"DISPATCH_HEAD_MISMATCH: dispatch expected_head_sha ({disp['expected_head_sha']}) != registered ({exp_head})!\n"
        )
        sys.exit(64)
    # Freeze the original envelope and provide a normalized copy for this run.
    disp_dir = os.path.join(meta["common_git"], "gate-receipts", "dispatches")
    os.makedirs(disp_dir, exist_ok=True)
    bbx_schema._atomic_write_json(os.path.join(disp_dir, f"{disp['dispatch_id']}.json"), raw_disp)
    bbx_schema._atomic_write_json(validated_path, disp)
PY

    [ "$IS_DISPATCH_JSON" = "0" ] || PROMPT_FILE="$VALIDATED_DISPATCH"

    if [ "$MODE" = "run-worker" ]; then
      verify_modern_cli_layout "exec"
      prepare_gateway_and_codex_home "none"
    else
      verify_modern_cli_layout "resume"
      prepare_gateway_and_codex_home "$SESSION_ID"
    fi

    TASK_TMP_REAL=$(ensure_safe_task_tmp "$WT_REAL")
    export TMPDIR="$TASK_TMP_REAL"
    export PYTHONDONTWRITEBYTECODE=1

    LOCK_FILE=$(python3 -B - "$WT_REAL" "$SCHEMA_PY" <<'PY'
import hashlib, importlib.util, os, sys
wt_real, schema_py = sys.argv[1:3]
spec = importlib.util.spec_from_file_location("bbx_schema", schema_py)
bbx_schema = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bbx_schema)
ldir = os.path.join(bbx_schema.get_config_dir(), "wt-locks")
os.makedirs(ldir, mode=0o700, exist_ok=True)
print(os.path.join(ldir, hashlib.sha1(wt_real.encode()).hexdigest() + ".lock"))
PY
    )

    # Acquire exclusive non-blocking per-clone attempt lock via python wrapper around execution
    IS_RESUME_FLAG="0"
    [ "$MODE" = "resume-worker" ] && IS_RESUME_FLAG="1"
    EFFECTIVE_PROMPT=$(build_effective_worker_prompt "$HOST_RUN_TMP" "$PLUGIN_AGENTS_RULE" "$PROMPT_FILE" "$IS_DISPATCH_JSON" "$IS_RESUME_FLAG")
    PRIV_OUT="$HOST_RUN_TMP/raw_last_message.out"
    SID_CAPTURE="$HOST_RUN_TMP/captured_session.txt"

    if [ "$MODE" = "run-worker" ]; then
      set -- --no-daemon -a never exec --ignore-user-config --skip-git-repo-check \
        --disable apps --disable unbounded_connection_retries --disable browser_use --disable computer_use \
        --disable plugins --disable remote_plugin --disable system_proxy_fallback \
        --cd "$WT_REAL" --sandbox workspace-write \
        -c 'approval_policy="never"' \
        -c 'web_search="disabled"' \
        -c 'analytics.enabled=false' \
        -c model_context_window=1000000 \
        -c model_auto_compact_token_limit=900000
    else
      set -- --no-daemon -a never exec resume --ignore-user-config --skip-git-repo-check \
        --disable apps --disable unbounded_connection_retries --disable browser_use --disable computer_use \
        --disable plugins --disable remote_plugin --disable system_proxy_fallback \
        -c 'sandbox_mode="workspace-write"' \
        -c 'approval_policy="never"' \
        -c 'web_search="disabled"' \
        -c 'analytics.enabled=false' \
        -c model_context_window=1000000 \
        -c model_auto_compact_token_limit=900000
    fi

    if [ "$FORCE_FILE_AUTH" = "1" ]; then
      set -- "$@" -c 'cli_auth_credentials_store="file"'
    fi

    case "$TIER" in
      sol)
        echo "[PLUGIN_EVENT:SOL_WORKER_RUN] target=$WT_REAL" >&2
        set -- "$@" -m "$SOL_MODEL" \
          -c 'model_reasoning_effort="xhigh"' \
          -c 'service_tier="ultrafast"' \
          -c 'features.ultrafast_mode=true'
        ;;
      astra)
        echo "[PLUGIN_EVENT:ASTRA_ESCALATION] target=$WT_REAL" >&2
        record_astra_escalation_external "$WT_META_JSON"
        set -- "$@" -m "$ASTRA_MODEL" \
          -c 'model_reasoning_effort="max"'
        ;;
      *)
        echo "Error: 未知编码档位 '$TIER' (仅支持 sol 或 astra)" >&2
        exit 64
        ;;
    esac

    if [ "$IS_DISPATCH_JSON" = "1" ]; then
      set -- "$@" --output-schema "$RECEIPT_SCHEMA" -o "$PRIV_OUT"
    elif [ -n "$OUT_FILE" ]; then
      set -- "$@" -o "$PRIV_OUT"
    fi

    if [ -n "$SESSION_ID" ]; then
      export CODEX_INITIAL_SESSION_ID="$SESSION_ID"
      set -- "$@" "$SESSION_ID" -
    else
      export CODEX_INITIAL_SESSION_ID=""
      set -- "$@" -
    fi

    # Check non-blocking exclusive per-worktree lock
    python3 -c '
import fcntl, os, sys
fd = os.open(sys.argv[1], os.O_CREAT | os.O_RDWR, 0o600)
try:
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    sys.stderr.write("CONCURRENT_ATTEMPT_DENY: 同一隔离工作树已有在途派工运行中！\n")
    sys.exit(74)
' "$LOCK_FILE"

    set +e
    run_codex_supervised "$EFFECTIVE_PROMPT" "$WT_REAL" "$SID_CAPTURE" "$@"
    RC=$?
    set -e

    # Persist captured codex_session_id back to host registry even if interrupted after session start
    if [ -f "$SID_CAPTURE" ]; then
      python3 -B - "$WT_META_JSON" "$SID_CAPTURE" "$SCHEMA_PY" <<'PY'
import importlib.util, json, os, sys
meta = json.loads(sys.argv[1])
sid = open(sys.argv[2], encoding="utf-8").read().strip()
spec = importlib.util.spec_from_file_location("bbx_schema", sys.argv[3])
bbx_schema = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bbx_schema)
if sid and bbx_schema.UUID_RE.match(sid):
    for p in (meta.get("meta_file"), meta.get("idx_file")):
        if p and os.path.isfile(p):
            d = json.load(open(p, encoding="utf-8"))
            if not d.get("codex_session_id"):
                d["codex_session_id"] = sid
                bbx_schema._atomic_write_json(p, d)
PY
    fi

    if [ "$RC" -eq 0 ] && [ "$IS_DISPATCH_JSON" = "1" ]; then
      [ -f "$PRIV_OUT" ] || {
        echo "RECEIPT_MISSING: Worker exited 0 without emitting structured receipt JSON!" >&2
        exit 70
      }
      REPO_REAL=$(printf '%s' "$WT_META_JSON" | python3 -c 'import json,sys; print(json.load(sys.stdin)["repo_real"])')
      EXP_HEAD=$(printf '%s' "$WT_META_JSON" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("expected_head_sha") or json.load(sys.stdin)["k_sha"])')
      REC_STATE=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("state",""))' "$PRIV_OUT")
      PINNED_OID=""
      DELTA_JSON="[]"
      if [ "$REC_STATE" = "completed" ]; then
        PINNED_OID=$("$WORKTREE_SH" import-steps "$REPO_REAL" "$WT_REAL" "$EXP_HEAD")
        DELTA_JSON=$(python3 -B - "$REPO_REAL" "$EXP_HEAD" "$PINNED_OID" "$SCHEMA_PY" <<'PY'
import importlib.util, json, sys
repo_real, exp_head, pinned_oid, schema_py = sys.argv[1:5]
spec = importlib.util.spec_from_file_location("bbx_schema", schema_py)
bbx_schema = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bbx_schema)
chain = bbx_schema.verify_single_parent_chain(repo_real, exp_head, pinned_oid, allow_empty=False)
print(json.dumps(chain))
PY
        )
      fi
      python3 -B "$SCHEMA_PY" validate-receipt \
        --file "$PRIV_OUT" \
        --dispatch-file "$PROMPT_FILE" \
        --pinned-tip-oid "$PINNED_OID" \
        --commits-json "$DELTA_JSON" >/dev/null

      if [ -n "$PINNED_OID" ]; then
        python3 -B - "$WT_META_JSON" "$PINNED_OID" "$SCHEMA_PY" <<'PY'
import importlib.util, json, os, sys
meta, pinned_oid, schema_py = json.loads(sys.argv[1]), sys.argv[2], sys.argv[3]
spec = importlib.util.spec_from_file_location("bbx_schema", schema_py)
bbx_schema = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bbx_schema)
for p in (meta.get("meta_file"), meta.get("idx_file")):
    if p and os.path.isfile(p):
        d = json.load(open(p, encoding="utf-8"))
        d["expected_head_sha"] = pinned_oid
        bbx_schema._atomic_write_json(p, d)
PY
      fi
      cp "$PRIV_OUT" "$TASK_TMP_REAL/receipt.json"
      if [ -n "$OUT_FILE" ]; then
        cp "$PRIV_OUT" "$OUT_FILE"
      fi
    elif [ "$RC" -eq 0 ] && [ -n "$OUT_FILE" ] && [ -f "$PRIV_OUT" ]; then
      cp "$PRIV_OUT" "$OUT_FILE"
    fi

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

    "$CODEX_EXE" --no-daemon -a never exec --sandbox read-only --help >/dev/null 2>&1 || {
      echo "REVIEW_BLOCKED: 当前 codex CLI 不支持受控只读参数" >&2
      exit 77
    }
    if [ "$MODE" = "run-reviewer" ]; then
      verify_modern_cli_layout "exec"
      prepare_gateway_and_codex_home "none"
    else
      verify_modern_cli_layout "resume"
      prepare_gateway_and_codex_home "$SESSION_ID"
    fi

    EFFECTIVE_REVIEW_PROMPT="$PROMPT_FILE"
    if [ "$MODE" = "run-reviewer" ]; then
      REVIEW_TMP_ROOT="${TMPDIR_HOST:-/tmp}"
      assert_outfile_outside_target "$TARGET_REAL" "$REVIEW_TMP_ROOT"
      EFFECTIVE_REVIEW_PROMPT=$(mktemp "$REVIEW_TMP_ROOT/bbx-review-prompt.XXXXXX")
      trap 'rm -f "$EFFECTIVE_REVIEW_PROMPT"' EXIT INT TERM
      {
        cat "$PLUGIN_REVIEWER_PROMPT"
        printf '\n\n---\n\n'
        cat "$PROMPT_FILE"
      } > "$EFFECTIVE_REVIEW_PROMPT"
    fi

    SNAP_BEFORE=$(dir_tree_snapshot "$TARGET_REAL")

    if [ "$MODE" = "run-reviewer" ]; then
      set -- --no-daemon -a never exec --ignore-user-config --skip-git-repo-check \
        --disable apps --disable unbounded_connection_retries --disable browser_use --disable computer_use \
        --disable plugins --disable remote_plugin --disable system_proxy_fallback \
        --cd "$TARGET_REAL" --sandbox read-only \
        -c 'approval_policy="never"' \
        -c 'web_search="disabled"' \
        -c 'analytics.enabled=false' \
        -m "$ASTRA_MODEL" \
        -c model_context_window=1000000 \
        -c model_auto_compact_token_limit=900000 \
        -c 'model_reasoning_effort="xhigh"'
      if [ "$FORCE_FILE_AUTH" = "1" ]; then
        set -- "$@" -c 'cli_auth_credentials_store="file"'
      fi
      if [ -n "$OUT_FILE" ]; then
        set -- "$@" -o "$OUT_FILE"
      fi
      export CODEX_INITIAL_SESSION_ID=""
      set -- "$@" -
    else
      set -- --no-daemon -a never exec resume --ignore-user-config --skip-git-repo-check \
        --disable apps --disable unbounded_connection_retries --disable browser_use --disable computer_use \
        --disable plugins --disable remote_plugin --disable system_proxy_fallback \
        -c 'sandbox_mode="read-only"' \
        -c 'approval_policy="never"' \
        -c 'web_search="disabled"' \
        -c 'analytics.enabled=false' \
        -m "$ASTRA_MODEL" \
        -c model_context_window=1000000 \
        -c model_auto_compact_token_limit=900000 \
        -c 'model_reasoning_effort="xhigh"'
      if [ "$FORCE_FILE_AUTH" = "1" ]; then
        set -- "$@" -c 'cli_auth_credentials_store="file"'
      fi
      if [ -n "$OUT_FILE" ]; then
        set -- "$@" -o "$OUT_FILE"
      fi
      export CODEX_INITIAL_SESSION_ID="$SESSION_ID"
      set -- "$@" "$SESSION_ID" -
    fi

    set +e
    run_codex_supervised "$EFFECTIVE_REVIEW_PROMPT" "$TARGET_REAL" "" "$@"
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
    verify_modern_cli_layout "exec"
    prepare_gateway_and_codex_home "none"

    PROMPT_TMP=$(mktemp "${TMPDIR:-/tmp}/plan_audit_prompt.XXXXXX")
    trap 'rm -f "$PROMPT_TMP"' EXIT INT TERM
    {
      printf '%s\n\n' "请以系统工程与安全边界终审视角审查以下实施计划，仅聚焦会导致事故或契约失效的 P0/P1 阻断性问题，给出具体行号、触发路径与最小修正建议（忽略非阻断的 P2 措辞细节）："
      cat "$PLAN_FILE"
    } > "$PROMPT_TMP"

    set -- --no-daemon -a never exec --ignore-user-config --skip-git-repo-check \
      --disable apps --disable unbounded_connection_retries --disable browser_use --disable computer_use \
      --disable plugins --disable remote_plugin --disable system_proxy_fallback \
      --cd "$REPO_REAL" --sandbox read-only \
      -c 'approval_policy="never"' \
      -c 'web_search="disabled"' \
      -c 'analytics.enabled=false' \
      -m "$ASTRA_MODEL" \
      -c model_context_window=1000000 \
      -c model_auto_compact_token_limit=900000 \
      -c 'model_reasoning_effort="max"'
    if [ "$FORCE_FILE_AUTH" = "1" ]; then
      set -- "$@" -c 'cli_auth_credentials_store="file"'
    fi
    if [ -n "$OUT_FILE" ]; then
      set -- "$@" -o "$OUT_FILE"
    fi
    set -- "$@" -
    run_codex_supervised "$PROMPT_TMP" "$REPO_REAL" "" "$@"
    ;;

  *)
    echo "Usage: $0 {probe|run-worker|resume-worker|run-reviewer|resume-reviewer|run-plan-audit} ..." >&2
    exit 64
    ;;
esac
