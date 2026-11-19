#!/usr/bin/env sh
# Sourced by codex-bridge.sh for this role.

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

REVIEW_TMP_ROOT="${TMPDIR_HOST:-/tmp}"
assert_outfile_outside_target "$TARGET_REAL" "$REVIEW_TMP_ROOT"
REVIEW_PROMPT_TMP=$(mktemp "$REVIEW_TMP_ROOT/bbx-review-prompt.XXXXXX")
trap 'rm -f "$REVIEW_PROMPT_TMP"' EXIT INT TERM
{
  cat "$PLUGIN_REVIEWER_PROMPT"
  printf '\n\n---\n\n'
  cat "$PROMPT_FILE"
} > "$REVIEW_PROMPT_TMP"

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
run_codex_supervised "$REVIEW_PROMPT_TMP" "$TARGET_REAL" "" "$@"
RC=$?
set -e

SNAP_AFTER=$(dir_tree_snapshot "$TARGET_REAL")
if [ "$SNAP_BEFORE" != "$SNAP_AFTER" ]; then
  echo "REVIEW_BLOCKED: 只读评审期间检测到目录状态变化，判定隔离失效！" >&2
  exit 78
fi
exit "$RC"
