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
  USER_INPUT_FILE="$2"
  IS_DISPATCH_JSON="$3"
  python3 -B - "$OUT_PROMPT_DIR" "$USER_INPUT_FILE" "$IS_DISPATCH_JSON" <<'PY'
import json, os, tempfile, sys

out_dir, user_p, is_json = sys.argv[1:4]
fd, out_p = tempfile.mkstemp(prefix="eff_prompt_", suffix=".md", dir=out_dir)
with os.fdopen(fd, "wb") as f:
    os.fchmod(f.fileno(), 0o600)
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

  EFFECTIVE_CODEX_HOME=$(python3 -B "$SCRIPT_DIR/bbx_pool_home.py" prepare "$CODEX_EXE" "${CODEX_HOME:-}" "$GW_OUT")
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

    prepare_gateway_and_codex_home "${SESSION_ID:-none}"
    TASK_TMP_REAL=$(ensure_safe_task_tmp "$WT_REAL")
    EFFECTIVE_PROMPT=$(build_effective_worker_prompt "$HOST_RUN_TMP" "$PROMPT_FILE" "$IS_DISPATCH_JSON")
    PRIV_OUT="$HOST_RUN_TMP/raw_last_message.out"
    SID_CAPTURE="$HOST_RUN_TMP/captured_session.txt"
    REPO_REAL=$(printf '%s' "$WT_META_JSON" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("repo_real", ""))')
    [ "$TIER" != "astra" ] || record_astra_escalation_external "$WT_META_JSON"

    set -- --codex "$CODEX_EXE" --role "$TIER" --cwd "$WT_REAL" --repo "$REPO_REAL" --session "$SESSION_ID" \
      --prompt "$EFFECTIVE_PROMPT" --output "$PRIV_OUT" --sid-out "$SID_CAPTURE"
    [ "$IS_DISPATCH_JSON" = "0" ] || set -- "$@" --schema "$RECEIPT_SCHEMA"

    RC=0
    python3 -B "$POOL_BRIDGE" "$@" || RC=$?

    # Persist captured codex_session_id back to host registry even if interrupted after session start
    if [ -f "$SID_CAPTURE" ]; then
      python3 -B - "$WT_META_JSON" "$SID_CAPTURE" "$SCHEMA_PY" "$MODE" <<'PY'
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
    fi

    if [ "$RC" -eq 0 ] && [ "$IS_DISPATCH_JSON" = "1" ]; then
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
      TASK_TMP_REAL=$(ensure_safe_task_tmp "$WT_REAL")
      python3 -B - "$SCRIPT_DIR" "$PRIV_OUT" "$TASK_TMP_REAL/receipt.json" "$OUT_FILE" "$SID_CAPTURE" <<'PY_RECEIPT'
import json, sys
from pathlib import Path

sys.path.insert(0, sys.argv[1])
from bbx_pool_home import write_private

raw_path, receipt_path, output, sid_path = sys.argv[2:6]
raw = Path(raw_path).read_bytes()
receipt = json.loads(raw)
write_private(Path(receipt_path), raw)
if output:
    write_private(Path(output), raw)
verification = receipt["verification"]
summary = receipt.get("diff_summary") or "\n".join(commit["summary"] for commit in receipt["commits"])[:800]
evidence = receipt.get("evidence") or verification["command"] + f" (exit {verification['exit_code']})"
print(json.dumps({
    "status": receipt["state"], "diff_summary": summary, "evidence": evidence[:600],
    "assumptions": receipt.get("assumptions") or [item[:300] for item in receipt["risks"]],
    "head_sha": receipt["head_sha"],
    "session_id": Path(sid_path).read_text().strip() if Path(sid_path).is_file() else "",
}, ensure_ascii=False, separators=(",", ":")))
PY_RECEIPT
    elif [ "$RC" -eq 0 ] && [ -f "$PRIV_OUT" ]; then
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
        printf '%s\n\n' "请审查以下实施计划中的 P0/P1 阻断性问题，给出具体行号、触发路径与最小修正建议。"
        cat "$PROMPT_FILE"
      } > "$REVIEW_TMP/plan.md"
      PROMPT_FILE="$REVIEW_TMP/plan.md"
    fi
    prepare_gateway_and_codex_home "${SESSION_ID:-none}"
    SNAP_BEFORE=$(dir_tree_snapshot "$TARGET_REAL")
    set -- --codex "$CODEX_EXE" --role "$ROLE" --cwd "$TARGET_REAL" --session "$SESSION_ID" \
      --prompt "$PROMPT_FILE" --output "$REVIEW_TMP/final" --sid-out "$REVIEW_TMP/session"
    [ -z "$EFFORT" ] || set -- "$@" --effort "$EFFORT"
    RC=0
    python3 -B "$POOL_BRIDGE" "$@" || RC=$?
    SNAP_AFTER=$(dir_tree_snapshot "$TARGET_REAL")
    if [ "$SNAP_BEFORE" != "$SNAP_AFTER" ]; then
      echo "REVIEW_BLOCKED: 只读评审期间检测到目录状态变化，判定隔离失效！" >&2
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
