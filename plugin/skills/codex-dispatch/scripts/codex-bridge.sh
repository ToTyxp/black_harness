#!/usr/bin/env sh
# 受控 Codex CLI 桥接器 (适配 codex-cli >= 0.170.0: Sol ultrafast + 运行时 Astra 升档自动留痕 + 跨仓自动注入 AGENTS.md 规范)
# 子命令:
#   codex-bridge.sh probe
#   codex-bridge.sh run-worker <sol|astra> <wt_dir> <prompt_file> [out_msg_file]
#   codex-bridge.sh run-reviewer <target_dir> <prompt_file> [out_msg_file]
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
    COMMON_GIT=$(realpath_py "$(git -C "$WT_REAL" rev-parse --git-common-dir)")
    BASE_HEAD=$(git -C "$WT_REAL" rev-parse HEAD 2>/dev/null || true)
    WT_BASE=$(basename "$WT_REAL")
    MOD_ID="${WT_BASE#wt-}"
    if [ -n "$BASE_HEAD" ] && [ -n "$MOD_ID" ]; then
      ESC_DIR="$COMMON_GIT/gate-receipts/escalations"
      mkdir -p "$ESC_DIR"
      python3 - "$ESC_DIR/${BASE_HEAD}__${MOD_ID}.json" "$BASE_HEAD" "$MOD_ID" <<'PY'
import datetime as dt, json, sys
out, k_sha, mod_id = sys.argv[1:4]
with open(out, "w", encoding="utf-8") as f:
    json.dump({
        "k_sha": k_sha,
        "module_id": mod_id,
        "escalated_to": "astra",
        "required_policy": "dual-judge",
        "recorded_at": dt.datetime.now(dt.timezone.utc).isoformat(),
    }, f, indent=2)
PY
    fi
  fi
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

  run-worker)
    TIER="${2:-}"
    WT_DIR="${3:-}"
    PROMPT_FILE="${4:-}"
    OUT_FILE="${5:-}"
    [ -n "$TIER" ] && [ -d "$WT_DIR" ] && [ -f "$PROMPT_FILE" ] || {
      echo "Usage: $0 run-worker <sol|astra> <wt_dir> <prompt_file> [out_msg_file]" >&2
      exit 64
    }
    WT_REAL=$(realpath_py "$WT_DIR")
    assert_isolated_wt_path "$WT_REAL"
    require_codex_exe
    mkdir -p "$WT_REAL/.task-tmp"
    export TMPDIR="$WT_REAL/.task-tmp"
    export PYTHONDONTWRITEBYTECODE=1

    EFFECTIVE_PROMPT="$PROMPT_FILE"
    if [ ! -f "$WT_REAL/AGENTS.md" ] && [ -f "$PLUGIN_AGENTS_RULE" ]; then
      EFFECTIVE_PROMPT="$WT_REAL/.task-tmp/effective_prompt.md"
      {
        cat "$PLUGIN_AGENTS_RULE"
        printf '\n\n---\n\n'
        cat "$PROMPT_FILE"
      } > "$EFFECTIVE_PROMPT"
    fi

    set -- -a never exec --skip-git-repo-check --cd "$WT_REAL" --sandbox workspace-write \
      -c 'approval_policy="never"' \
      -c model_context_window=1000000 \
      -c model_auto_compact_token_limit=900000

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

    "$CODEX_EXE" "$@" - < "$EFFECTIVE_PROMPT"
    RC=$?
    print_latest_session_hint
    exit "$RC"
    ;;

  run-reviewer)
    TARGET_DIR="${2:-}"
    PROMPT_FILE="${3:-}"
    OUT_FILE="${4:-}"
    [ -d "$TARGET_DIR" ] && [ -f "$PROMPT_FILE" ] || {
      echo "Usage: $0 run-reviewer <target_dir> <prompt_file> [out_msg_file]" >&2
      exit 64
    }
    require_codex_exe
    TARGET_REAL=$(realpath_py "$TARGET_DIR")

    "$CODEX_EXE" -a never exec --sandbox read-only --help >/dev/null 2>&1 || {
      echo "REVIEW_BLOCKED: 当前 codex CLI 不支持受控只读参数" >&2
      exit 77
    }
    SNAP_BEFORE=$(python3 -c '
import hashlib, os, sys
root = sys.argv[1]
h = hashlib.sha256()
for dirpath, dirnames, filenames in os.walk(root):
    dirnames[:] = sorted(d for d in dirnames if d != ".git")
    for fn in sorted(filenames):
        p = os.path.join(dirpath, fn)
        if os.path.islink(p):
            continue
        st = os.stat(p)
        h.update(f"{os.path.relpath(p, root)}:{st.st_size}:{st.st_mtime_ns}\n".encode())
print(h.hexdigest())
' "$TARGET_REAL")

    set -- -a never exec --skip-git-repo-check --cd "$TARGET_REAL" --sandbox read-only \
      -c 'approval_policy="never"' \
      -m "$ASTRA_MODEL" \
      -c model_context_window=1000000 \
      -c model_auto_compact_token_limit=900000 \
      -c 'model_reasoning_effort="xhigh"'
    if [ -n "$OUT_FILE" ]; then
      set -- "$@" -o "$OUT_FILE"
    fi

    "$CODEX_EXE" "$@" - < "$PROMPT_FILE"
    RC=$?

    SNAP_AFTER=$(python3 -c '
import hashlib, os, sys
root = sys.argv[1]
h = hashlib.sha256()
for dirpath, dirnames, filenames in os.walk(root):
    dirnames[:] = sorted(d for d in dirnames if d != ".git")
    for fn in sorted(filenames):
        p = os.path.join(dirpath, fn)
        if os.path.islink(p):
            continue
        st = os.stat(p)
        h.update(f"{os.path.relpath(p, root)}:{st.st_size}:{st.st_mtime_ns}\n".encode())
print(h.hexdigest())
' "$TARGET_REAL")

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
    PROMPT_TMP=$(mktemp "${TMPDIR:-/tmp}/plan_audit_prompt.XXXXXX")
    trap 'rm -f "$PROMPT_TMP"' EXIT INT TERM
    {
      printf '%s\n\n' "请以系统工程与安全边界终审视角审查以下实施计划，仅聚焦会导致事故或契约失效的 P0/P1 阻断性问题，给出具体行号、触发路径与最小修正建议（忽略非阻断的 P2 措辞细节）："
      cat "$PLAN_FILE"
    } > "$PROMPT_TMP"

    set -- -a never exec --skip-git-repo-check --cd "$REPO_REAL" --sandbox read-only \
      -c 'approval_policy="never"' \
      -m "$ASTRA_MODEL" \
      -c model_context_window=1000000 \
      -c model_auto_compact_token_limit=900000 \
      -c 'model_reasoning_effort="max"'
    if [ -n "$OUT_FILE" ]; then
      set -- "$@" -o "$OUT_FILE"
    fi
    "$CODEX_EXE" "$@" - < "$PROMPT_TMP"
    ;;

  *)
    echo "Usage: $0 {probe|run-worker|run-reviewer|run-plan-audit} ..." >&2
    exit 64
    ;;
esac
