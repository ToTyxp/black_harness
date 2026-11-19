#!/usr/bin/env sh
# Sourced by codex-bridge.sh for this role.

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
BBX_BRIDGE_COMPACT_OUTPUT="$IS_DISPATCH_JSON" run_codex_supervised "$EFFECTIVE_PROMPT" "$WT_REAL" "$SID_CAPTURE" "$@"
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

if [ "$IS_DISPATCH_JSON" = "0" ]; then
  print_latest_session_hint
fi
exit "$RC"
