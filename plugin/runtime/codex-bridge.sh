#!/usr/bin/env sh
# BBX V7.1 Codex bridge. Worker metadata and receipt validation stay host-side.
# Reviewer and plan-audit commands accept an optional --effort LEVEL.

set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
PLUGIN_ROOT=$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd)
GATEWAY_PY="$PLUGIN_ROOT/scripts/codex_net_gateway.py"
SCHEMA_PY="$PLUGIN_ROOT/scripts/bbx_schema.py"
RECEIPT_SCHEMA="$PLUGIN_ROOT/schemas/receipt.schema.json"
WORKTREE_SH="$SCRIPT_DIR/worktree.sh"
POOL_BRIDGE="$SCRIPT_DIR/bbx_pool_bridge.py"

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
  python3 -B - "$1" <<'PY'
import os, stat, sys
from pathlib import Path

task_tmp = Path(os.path.realpath(sys.argv[1])) / ".task-tmp"
if task_tmp.is_symlink():
    print(f"SECURITY_DENY: .task-tmp 严禁为符号链接 ({task_tmp})！", file=sys.stderr)
    sys.exit(94)
os.makedirs(task_tmp, mode=0o700, exist_ok=True)
st = task_tmp.lstat()
if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
    print(f"SECURITY_DENY: .task-tmp 归属或文件类型异常 ({task_tmp})！", file=sys.stderr)
    sys.exit(94)
task_tmp.chmod(0o700)
print(task_tmp)
sys.exit(0)
PY
}

validate_worker_dispatch() {
  python3 -B - "$PLUGIN_ROOT/scripts" "$@" <<'PY'
import json, sys
from pathlib import Path

sys.path.insert(0, sys.argv[1])
from bbx_schema import SchemaError, _atomic_write_json, validate_dispatch_envelope

raw_meta, mode, cli_sid, source, is_json, validated_path = sys.argv[2:]
meta = json.loads(raw_meta)
bound_sid = meta.get("codex_session_id")
if mode == "resume-worker" and bound_sid and bound_sid.lower() != cli_sid.lower():
    print(
        f"SESSION_HIJACK_DENY: 传入 session_id ({cli_sid}) 与该工作树绑定的会话 ({bound_sid}) 不匹配！",
        file=sys.stderr,
    )
    sys.exit(64)
if is_json != "1":
    sys.exit(0)

raw_disp = json.loads(Path(source).read_text(encoding="utf-8"))
try:
    disp = validate_dispatch_envelope(
        raw_disp,
        repo_dir=meta.get("repo_real") or "",
        expected_session_id=(bound_sid or cli_sid or None) if mode == "resume-worker" else None,
    )
except SchemaError as exc:
    print(f"{exc.code}: {exc.message}", file=sys.stderr)
    sys.exit(exc.exit_code)
if mode == "run-worker" and disp["kind"] != "initial":
    print("DISPATCH_KIND_MISMATCH: run-worker requires dispatch kind='initial'", file=sys.stderr)
    sys.exit(64)
if mode == "resume-worker" and disp["kind"] not in ("review_delta", "continuation"):
    print("DISPATCH_KIND_MISMATCH: resume-worker requires 'review_delta' or 'continuation'", file=sys.stderr)
    sys.exit(64)
if disp["module_id"] != meta.get("module_id") or disp["base_sha"] != meta.get("k_sha"):
    print("DISPATCH_META_MISMATCH: dispatch module_id or base_sha does not match registered clone!", file=sys.stderr)
    sys.exit(64)
exp_head = meta.get("expected_head_sha") or meta.get("k_sha")
if disp["expected_head_sha"] != exp_head:
    print(
        f"DISPATCH_HEAD_MISMATCH: dispatch expected_head_sha ({disp['expected_head_sha']}) != registered ({exp_head})!",
        file=sys.stderr,
    )
    sys.exit(64)

# Freeze the original envelope and provide a normalized copy for this run.
disp_dir = Path(meta["common_git"]) / "gate-receipts" / "dispatches"
disp_dir.mkdir(parents=True, exist_ok=True)
_atomic_write_json(str(disp_dir / f"{disp['dispatch_id']}.json"), raw_disp)
_atomic_write_json(validated_path, disp)
sys.exit(0)
PY
}

prepare_worker_prompt() {
  python3 -B - "$PLUGIN_ROOT/scripts" "$@" <<'PY'
import json, os, sys, tempfile
from pathlib import Path

sys.path.insert(0, sys.argv[1])
from bbx_schema import _atomic_write_json

out_dir, source, is_json, task_tmp = sys.argv[2:]
if is_json == "1":
    disp = json.loads(Path(source).read_text(encoding="utf-8"))
    _atomic_write_json(str(Path(task_tmp) / "scope.json"), disp["scope"])
    header = (
        "## BBX V7 Structured Task Envelope (bbx.dispatch.v1)\n"
        "- Read referenced files directly from repository paths in `context_refs`.\n"
        "- Record atomic progress commits in this single sprint via `./.task-tmp/bbx-step-git add ...` and `./.task-tmp/bbx-step-git commit ...`.\n"
        "- When the index is empty and committing only explicitly named tracked files, use "
        "`./.task-tmp/bbx-step-git commit -m ... -- <paths>` to skip the separate add step.\n"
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
sys.exit(0)
PY
}

persist_worker_session() {
  python3 -B - "$1" "$2" "$SCHEMA_PY" "$3" <<'PY'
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
            if sys.argv[4] == "run-worker" or not d.get("codex_session_id"):
                d["codex_session_id"] = sid
                bbx_schema._atomic_write_json(p, d)
PY
}

write_worker_anomaly() {
  python3 -B - "$PLUGIN_ROOT/scripts" "$SCRIPT_DIR" "$@" <<'PY'
import json, sys
from pathlib import Path

sys.path[:0] = sys.argv[1:3]
from bbx_schema import HEX40_RE, UUID_RE, _atomic_write_json
from bbx_pool_home import read_json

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


task_tmp, raw_meta, dispatch_path, phase, exit_code, session, *turn = sys.argv[3:]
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
sys.exit(0)
PY
}

is_salvaged_completion() {
  python3 -B - "$SCRIPT_DIR" "$@" <<'PY'
import subprocess, sys
from pathlib import Path

sys.path.insert(0, sys.argv[1])
from bbx_pool_home import read_json

task_tmp, dispatch_path, receipt_path, expected = sys.argv[2:]
dispatch = read_json(Path(dispatch_path), {})
receipt = read_json(Path(receipt_path), {})
if (dispatch.get("kind") != "continuation" or expected == dispatch["base_sha"]
        or receipt.get("commits") != [] or receipt.get("head_sha") != expected):
    sys.exit(1)
step_repo = Path(task_tmp) / "step-repo.git"
if step_repo.is_symlink() or not step_repo.is_dir():
    sys.exit(1)
ref = subprocess.run(
    ["git", f"--git-dir={step_repo}", "show-ref", "--verify", "--hash", "refs/heads/step"],
    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
)
sys.exit(0 if ref.returncode == 0 and ref.stdout.strip() == expected else 1)
PY
}

prepare_gateway_and_codex_home() {
  PREFLIGHT_SID="${1:-none}"
  [ -n "$PREFLIGHT_SID" ] || PREFLIGHT_SID="none"
  PREFLIGHT_REASON="codex_home_preflight_failed"
  BUDGET_MS="${CODEX_GATEWAY_BUDGET_MS:-8000}"

  if ! GW_OUT=$(python3 -B "$GATEWAY_PY" ensure-running --budget-ms "$BUDGET_MS" --require-ready-port bridge 2>&1); then
    PREFLIGHT_REASON=$(printf '%s' "$GW_OUT" | python3 -c 'import json,sys
raw=sys.stdin.read().strip()
try:
    d=json.loads(raw.splitlines()[-1])
    print(d.get("error_code") or "gateway_preflight_failed")
except Exception:
    print("gateway_preflight_failed")' 2>/dev/null || echo "gateway_preflight_failed")
    echo "[CODEX_UPSTREAM_TIMEOUT] Aborted before session start: phase=preflight reason=$PREFLIGHT_REASON session_id=$PREFLIGHT_SID" >&2
    return 75
  fi

  EFFECTIVE_CODEX_HOME=$(python3 -B "$SCRIPT_DIR/bbx_pool_home.py" prepare "$CODEX_EXE" "${CODEX_HOME:-}" "$GW_OUT") || return $?
  export CODEX_HOME="$EFFECTIVE_CODEX_HOME"
}

record_bridge_event() {
  python3 -B "$POOL_BRIDGE" bridge-event --action "$1" --rc "$2" --workspace "$3" --diag="$4" || true
}

dir_tree_snapshot() {
  python3 -B "$POOL_BRIDGE" dir-tree-snapshot "$1"
}

assert_outfile_outside_target() {
  [ -n "${2:-}" ] || return 0
  python3 - "$1" "$2" <<'PY'
import os, sys
target_real = os.path.realpath(sys.argv[1])
out_real = os.path.realpath(os.path.expanduser(sys.argv[2]))
if out_real == target_real or out_real.startswith(target_real + os.sep):
    sys.stderr.write(f"Error: out_msg_file ({out_real}) 不得位于被审只读目录 ({target_real}) 内部！\n")
    sys.exit(64)
PY
}

require_codex_exe() {
  CODEX_EXE=$(find_codex || true)
  if [ -z "$CODEX_EXE" ]; then
    echo "Error: 未在 PATH / nvm / Homebrew / Volta / fnm 中找到 codex CLI。" >&2
    exit 127
  fi
  CODEX_EXE=$(realpath_py "$CODEX_EXE")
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
case "$MODE" in
  probe)
    [ "$#" -le 2 ] || exit 64
    PROBE_FORMAT="${2:-}"
    case "$PROBE_FORMAT" in --stats|"") ;; *) exit 64 ;; esac
    require_codex_exe
    CODEX_VERSION=$("$CODEX_EXE" --version)
    verify_modern_cli_layout "exec"
    GW_RC=0
    GW_PROBE=$(python3 -B "$GATEWAY_PY" ensure-running --budget-ms "${CODEX_GATEWAY_BUDGET_MS:-8000}" --require-ready-port bridge) || GW_RC=$?
    if [ "$GW_RC" -ne 0 ]; then
      python3 -B "$POOL_BRIDGE" probe-event 75
      printf '[CODEX_UPSTREAM_TIMEOUT] Gateway probe failed (exit %s)\n' "$GW_RC" >&2
      exit 75
    fi
    GW_SUM=$(printf '%s' "$GW_PROBE" | python3 -c 'import json,sys; d=json.load(sys.stdin); bp=d.get("bridge_port"); sb=d.get("selected_bridge"); al=",".join(d.get("allow_countries",[])); print(f"bridge_port={bp} selected={sb} allow={al}")')
    if [ "$PROBE_FORMAT" = "--stats" ]; then
      exec python3 -B "$POOL_BRIDGE" probe-event 0 --stats
    fi
    POOL_STATUS=$(python3 -B "$POOL_BRIDGE" probe-event 0)
    printf '%s\n' "$CODEX_VERSION"
    echo "PROBE_OK: codex=$CODEX_EXE gateway=($GW_SUM) pool=$POOL_STATUS"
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
    case "$TIER" in sol|astra) ;; *) exit 64 ;; esac
    LOCK_FILE=$(python3 -B - "$WT_REAL" "$PLUGIN_ROOT/scripts" <<'PY_LOCK'
import hashlib, os, sys

sys.path.insert(0, sys.argv[2])
from bbx_schema import get_config_dir

directory = os.path.join(get_config_dir(), "wt-locks")
os.makedirs(directory, mode=0o700, exist_ok=True)
print(os.path.join(directory, hashlib.sha1(sys.argv[1].encode()).hexdigest() + ".lock"))
PY_LOCK
    )
    if ! python3 -B -c '
import fcntl, os, sys

try:
    fd = int(os.environ.get("BBX_LOCK_FD", ""))
    if fd < 3 or not os.path.samestat(os.fstat(fd), os.stat(sys.argv[1])):
        sys.exit(1)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
except (OSError, ValueError):
    sys.exit(1)
' "$LOCK_FILE"; then
      exec python3 -B "$SCRIPT_DIR/bbx_flock.py" try "$LOCK_FILE" sh "$0" "$@"
    fi
    WT_META_JSON=$(resolve_verified_wt_meta "$WT_REAL")
    require_codex_exe

    # Keep the validated dispatch, assembled prompt and raw receipt outside the worker clone.
    HOST_RUN_TMP=$(mktemp -d "${TMPDIR_HOST:-/tmp}/bbx-bridge-priv.XXXXXX")
    cleanup_worker_tmp() {
      rm -rf "$HOST_RUN_TMP"
    }
    trap cleanup_worker_tmp EXIT
    trap 'exit 130' INT
    trap 'exit 143' TERM
    chmod 700 "$HOST_RUN_TMP"
    VALIDATED_DISPATCH="$HOST_RUN_TMP/dispatch.json"

    # Validate session binding & optional bbx.dispatch.v1 envelope BEFORE preflight/execution
    IS_DISPATCH_JSON="0"
    case "$PROMPT_FILE" in
      *.json) IS_DISPATCH_JSON="1" ;;
    esac

    validate_worker_dispatch \
      "$WT_META_JSON" "$MODE" "$SESSION_ID" "$PROMPT_FILE" "$IS_DISPATCH_JSON" "$VALIDATED_DISPATCH"

    [ "$IS_DISPATCH_JSON" = "0" ] || PROMPT_FILE="$VALIDATED_DISPATCH"

    TASK_TMP_REAL=$(ensure_safe_task_tmp "$WT_REAL")
    rm -f -- "$TASK_TMP_REAL/worker-anomaly.json"
    PREFLIGHT_RC=0
    prepare_gateway_and_codex_home "${SESSION_ID:-none}" || PREFLIGHT_RC=$?
    if [ "$PREFLIGHT_RC" -ne 0 ]; then
      record_bridge_event "${TIER}_worker_run" "$PREFLIGHT_RC" "$WT_REAL" "preflight: $PREFLIGHT_REASON"
      write_worker_anomaly "$TASK_TMP_REAL" "$WT_META_JSON" \
        "$VALIDATED_DISPATCH" preflight "$PREFLIGHT_RC" "$SESSION_ID" || exit "$PREFLIGHT_RC"
      exit "$PREFLIGHT_RC"
    fi
    EFFECTIVE_PROMPT=$(prepare_worker_prompt \
      "$HOST_RUN_TMP" "$PROMPT_FILE" "$IS_DISPATCH_JSON" "$TASK_TMP_REAL")
    PRIV_OUT="$HOST_RUN_TMP/raw_last_message.out"
    SID_CAPTURE="$HOST_RUN_TMP/captured_session.txt"
    ANOMALY_CAPTURE="$HOST_RUN_TMP/turn-anomaly.json"
    REPO_REAL=$(printf '%s' "$WT_META_JSON" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("repo_real", ""))')

    set -- --codex "$CODEX_EXE" --role "$TIER" --cwd "$WT_REAL" --repo "$REPO_REAL" --session "$SESSION_ID" \
      --prompt "$EFFECTIVE_PROMPT" --output "$PRIV_OUT" --sid-out "$SID_CAPTURE" --anomaly-out "$ANOMALY_CAPTURE"
    [ "$IS_DISPATCH_JSON" = "0" ] || set -- "$@" --schema "$RECEIPT_SCHEMA"

    RC=0
    python3 -B "$POOL_BRIDGE" "$@" || RC=$?

    # Persist captured codex_session_id back to host registry even if interrupted after session start
    if [ -f "$SID_CAPTURE" ]; then
      persist_worker_session "$WT_META_JSON" "$SID_CAPTURE" "$MODE"
    fi

    if [ "$RC" -ne 0 ]; then
      TASK_TMP_REAL=$(ensure_safe_task_tmp "$WT_REAL") || exit "$RC"
      SALVAGE_OUT=""
      SALVAGE_RC=0
      if [ "$IS_DISPATCH_JSON" = "1" ] && [ "$RC" -eq 75 ]; then
        SALVAGE_OUT="$HOST_RUN_TMP/salvage.json"
        SALVAGE_ERR="$HOST_RUN_TMP/salvage.stderr"
        "$WORKTREE_SH" salvage-steps "$REPO_REAL" "$WT_REAL" "$PROMPT_FILE" \
          >"$SALVAGE_OUT" 2>"$SALVAGE_ERR" || SALVAGE_RC=$?
        if [ "$SALVAGE_RC" -ne 64 ] && [ -s "$SALVAGE_ERR" ]; then
          cat "$SALVAGE_ERR" >&2
        fi
      fi
      write_worker_anomaly "$TASK_TMP_REAL" "$WT_META_JSON" \
        "$VALIDATED_DISPATCH" turn "$RC" "$SESSION_ID" \
        "$SID_CAPTURE" "$ANOMALY_CAPTURE" "$SALVAGE_OUT" "$SALVAGE_RC" || exit "$RC"
    elif [ "$IS_DISPATCH_JSON" = "1" ]; then
      [ -f "$PRIV_OUT" ] || {
        echo "RECEIPT_MISSING: Worker exited 0 without emitting structured receipt JSON!" >&2
        exit 70
      }
      REPO_REAL=$(printf '%s' "$WT_META_JSON" | python3 -c 'import json,sys; print(json.load(sys.stdin)["repo_real"])')
      EXP_HEAD=$(printf '%s' "$WT_META_JSON" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d.get("expected_head_sha") or d["k_sha"])')
      REC_STATE=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("state",""))' "$PRIV_OUT")
      PINNED_OID=""
      DELTA_JSON="[]"
      if [ "$REC_STATE" = "completed" ]; then
        TASK_TMP_REAL=$(ensure_safe_task_tmp "$WT_REAL")
        if is_salvaged_completion "$TASK_TMP_REAL" "$PROMPT_FILE" "$PRIV_OUT" "$EXP_HEAD"; then
          PINNED_OID="$EXP_HEAD"
        else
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
      TASK_TMP_REAL=$(ensure_safe_task_tmp "$WT_REAL")
      python3 -B "$POOL_BRIDGE" render-receipt \
        --wt-meta "$WT_META_JSON" --dispatch "$PROMPT_FILE" --raw-receipt "$PRIV_OUT" \
        --receipt-out "$TASK_TMP_REAL/receipt.json" --out-file "$OUT_FILE" --sid-file "$SID_CAPTURE"
    elif [ -f "$PRIV_OUT" ]; then
      [ -z "$OUT_FILE" ] || cp "$PRIV_OUT" "$OUT_FILE"
      cat "$PRIV_OUT"
    fi
    if [ -f "$SID_CAPTURE" ]; then
      printf '[CODEX_SESSION_ID=%s]\n' "$(cat "$SID_CAPTURE")" >&2
    fi
    exit "$RC"
    ;;

  run-reviewer|resume-reviewer|run-plan-audit)
    shift
    EFFORT=""
    if [ "${1:-}" = "--effort" ]; then
      EFFORT="${2:-}"
      case "$EFFORT" in low|medium|high|xhigh|max) ;; *) exit 64 ;; esac
      shift 2
    fi
    SESSION_ID=""
    ROLE="reviewer"
    if [ "$MODE" = "resume-reviewer" ]; then
      SESSION_ID="${1:-}"
      is_valid_session_uuid "$SESSION_ID" || exit 64
      shift
    elif [ "$MODE" = "run-plan-audit" ]; then
      ROLE="plan-audit"
    fi
    TARGET_DIR="${1:-}"
    PROMPT_FILE="${2:-}"
    [ -d "$TARGET_DIR" ] && [ -f "$PROMPT_FILE" ] || exit 64
    shift 2
    OUT_FILE=""
    if [ "$#" -gt 0 ] && [ "$1" != "--effort" ]; then
      OUT_FILE="$1"
      shift
    fi
    if [ "$#" -eq 2 ] && [ "$1" = "--effort" ] && [ -z "$EFFORT" ]; then
      EFFORT="$2"
      case "$EFFORT" in low|medium|high|xhigh|max) ;; *) exit 64 ;; esac
      shift 2
    fi
    [ "$#" -eq 0 ] || exit 64
    require_codex_exe
    TARGET_REAL=$(realpath_py "$TARGET_DIR")
    assert_outfile_outside_target "$TARGET_REAL" "$OUT_FILE"
    REVIEW_TMP_ROOT="${TMPDIR_HOST:-/tmp}"
    assert_outfile_outside_target "$TARGET_REAL" "$REVIEW_TMP_ROOT"
    REVIEW_TMP=$(mktemp -d "$REVIEW_TMP_ROOT/bbx-review.XXXXXX")
    trap 'rm -rf "$REVIEW_TMP"' EXIT
    trap 'exit 130' INT
    trap 'exit 143' TERM
    if [ "$ROLE" = "plan-audit" ]; then
      {
        printf '%s\n\n' "# Target Plan Document for Review"
        cat "$PROMPT_FILE"
      } > "$REVIEW_TMP/plan.md"
      PROMPT_FILE="$REVIEW_TMP/plan.md"
    fi
    REVIEW_ACTION="reviewer_run"
    [ "$ROLE" != "plan-audit" ] || REVIEW_ACTION="plan_audit_run"
    PREFLIGHT_RC=0
    prepare_gateway_and_codex_home "${SESSION_ID:-none}" || PREFLIGHT_RC=$?
    if [ "$PREFLIGHT_RC" -ne 0 ]; then
      record_bridge_event "$REVIEW_ACTION" "$PREFLIGHT_RC" "$TARGET_REAL" "preflight: $PREFLIGHT_REASON"
      exit "$PREFLIGHT_RC"
    fi
    SNAP_BEFORE=$(dir_tree_snapshot "$TARGET_REAL")
    set -- --codex "$CODEX_EXE" --role "$ROLE" --cwd "$TARGET_REAL" --session "$SESSION_ID" \
      --prompt "$PROMPT_FILE" --output "$REVIEW_TMP/final" --sid-out "$REVIEW_TMP/session"
    [ -z "$EFFORT" ] || set -- "$@" --effort "$EFFORT"
    RC=0
    python3 -B "$POOL_BRIDGE" "$@" || RC=$?
    SNAP_AFTER=$(dir_tree_snapshot "$TARGET_REAL")
    if [ "$SNAP_BEFORE" != "$SNAP_AFTER" ]; then
      echo "REVIEW_BLOCKED: 只读评审期间检测到目录状态变化，判定隔离失效！" >&2
      record_bridge_event "$REVIEW_ACTION" 78 "$TARGET_REAL" "REVIEW_BLOCKED"
      exit 78
    fi
    if [ -f "$REVIEW_TMP/session" ]; then
      printf '[CODEX_SESSION_ID=%s]\n' "$(cat "$REVIEW_TMP/session")" >&2
    fi
    if [ "$RC" -eq 0 ] && [ -f "$REVIEW_TMP/final" ]; then
      [ -z "$OUT_FILE" ] || cp "$REVIEW_TMP/final" "$OUT_FILE"
      cat "$REVIEW_TMP/final"
    fi
    exit "$RC"
    ;;

  *)
    echo "Usage: $0 {probe|run-worker|resume-worker|run-reviewer|resume-reviewer|run-plan-audit} ..." >&2
    exit 64
    ;;
esac
