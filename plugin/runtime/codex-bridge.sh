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
  python3 -B "$SCRIPT_DIR/prompts/bridge-supervisor.py" "$PROMPT_INPUT_FILE" "$RUN_CWD" "$SID_CAPTURE_FILE" "$GATEWAY_PY" "$CODEX_EXE" "$@"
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
    . "$SCRIPT_DIR/prompts/bridge-worker.sh"
    ;;

  run-reviewer|resume-reviewer)
    . "$SCRIPT_DIR/prompts/bridge-reviewer.sh"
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
