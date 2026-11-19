#!/usr/bin/env sh
# BBX V7.0 Isolated Clone & Step-Bundle Manager (`--no-local` + Quarantined Single-OID Import)
#
# Guarantees:
# 1. Uses `git clone --no-local` (zero hardlinks / zero alternates to host `.git/objects`).
# 2. Initializes `<wt>/.task-tmp/step-repo.git` with dedicated BBX Agent Git identity and 0.01s
#    local `pre-commit` + `commit-msg` helper hooks so Sol commits steps in a single sprint
#    without needing write access to Seatbelt-protected `<wt>/.git`.
# 3. Host NEVER runs privileged git directly on untrusted `step-repo.git`; exports bundle under
#    Seatbelt read-only confinement, verifies & unpacks inside a fresh host quarantine bare repo,
#    and pins a single immutable `imported_tip_oid`.
#
# Subcommands:
#   worktree.sh create <repo_dir> <run_id> <module_id> <base_sha> [--mode agile|strict] [--tasks <tasks_rel>] [--goal <text>]
#   worktree.sh import-steps <repo_dir> <wt_dir> [expected_base_sha]
#   worktree.sh recast <repo_dir> <wt_dir> <base_sha> <tasks_rel_path>
#   worktree.sh commit-from-host <repo_dir> <wt_dir> <base_sha> <tasks_rel_path> [commit_msg]
#   worktree.sh land-agile <repo_dir> <wt_dir> <dispatch_file> <receipt_file> [--tasks <tasks_rel>] [--cleanup]
#   worktree.sh cleanup <repo_dir> <wt_dir>

set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
PLUGIN_ROOT=$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd)
SCHEMA_PY="$PLUGIN_ROOT/scripts/bbx_schema.py"
RO_CHECK_SH="$SCRIPT_DIR/gate/run-readonly-check.sh"

ACTION="${1:-}"

is_40_hex() {
  printf '%s' "$1" | grep -Eq '^[0-9a-f]{40}$'
}

realpath_py() {
  python3 -c 'import os, sys; print(os.path.realpath(os.path.expanduser(sys.argv[1])))' "$1"
}

init_step_repo_and_hooks() {
  REPO_REAL="$1"
  WT_REAL="$2"
  BASE_SHA="$3"
  MODULE_ID="$4"
  MODE_VAL="$5"
  SCOPE_JSON_PATH="$6"

  TASK_TMP="$WT_REAL/.task-tmp"
  STEP_GIT="$TASK_TMP/step-repo.git"
  rm -rf "$STEP_GIT"
  mkdir -p "$TASK_TMP"
  chmod 700 "$TASK_TMP"

  git clone --bare --no-local --quiet "$REPO_REAL" "$STEP_GIT"
  git --git-dir="$STEP_GIT" update-ref refs/heads/step "$BASE_SHA"
  git --git-dir="$STEP_GIT" symbolic-ref HEAD refs/heads/step
  git --git-dir="$STEP_GIT" --work-tree="$WT_REAL" read-tree "$BASE_SHA"

  W_NAME="${BBX_WORKER_GIT_NAME:-BBX Sol}"
  W_EMAIL="${BBX_WORKER_GIT_EMAIL:-sol@bbx.local}"
  git --git-dir="$STEP_GIT" config user.name "$W_NAME"
  git --git-dir="$STEP_GIT" config user.email "$W_EMAIL"
  git --git-dir="$STEP_GIT" config commit.gpgsign false
  git --git-dir="$STEP_GIT" config gc.auto 0

  mkdir -p "$STEP_GIT/hooks"
  cat > "$STEP_GIT/hooks/pre-commit" <<EOF
#!/usr/bin/env sh
set -eu
exec python3 -B "$SCHEMA_PY" check-staged --git-dir "$STEP_GIT" --work-tree "$WT_REAL" --scope-json "$SCOPE_JSON_PATH"
EOF
  cat > "$STEP_GIT/hooks/commit-msg" <<EOF
#!/usr/bin/env sh
set -eu
exec python3 -B "$SCHEMA_PY" check-commit-msg --msg-file "\$1" --module-id "$MODULE_ID" --mode "$MODE_VAL"
EOF
  chmod 755 "$STEP_GIT/hooks/pre-commit" "$STEP_GIT/hooks/commit-msg"
  cp "$SCRIPT_DIR/bbx-step-git.sh" "$TASK_TMP/bbx-step-git"
  chmod 755 "$TASK_TMP/bbx-step-git"
}

quarantine_import_step_repo() {
  REPO_REAL="$1"
  WT_REAL="$2"
  EXPECTED_BASE="$3"
  REF_DEST="$4"

  python3 -B - "$REPO_REAL" "$WT_REAL" "$EXPECTED_BASE" "$REF_DEST" <<'PY'
import os, shutil, subprocess, tempfile, sys

repo_real, wt_real, expected_base, ref_dest = sys.argv[1:5]
step_git = os.path.join(wt_real, ".task-tmp", "step-repo.git")
if not os.path.isdir(step_git) or os.path.islink(step_git):
    sys.stderr.write(f"IMPORT_REJECT: Missing or symlinked step-repo.git in {wt_real}\n")
    sys.exit(70)

q_root = tempfile.mkdtemp(prefix="bbx-quarantine-")
try:
    bundle_file = os.path.join(q_root, "export.bundle")
    clean_env = {
        "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin",
        "HOME": q_root,
        "TMPDIR": q_root,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_TERMINAL_PROMPT": "0",
    }
    sb_prof = (
        f'(version 1)(allow default)(deny network*)(deny file-write*)'
        f'(allow file-write* (subpath "{os.path.realpath(q_root)}") (literal "/dev/null"))'
    )
    export_cmd = [
        "git",
        "-c", "core.hooksPath=/dev/null",
        "-c", "core.fsmonitor=false",
        "-c", "protocol.allow=never",
        f"--git-dir={step_git}",
        "bundle", "create", bundle_file, "refs/heads/step",
    ]
    if os.path.exists("/usr/bin/sandbox-exec"):
        rc = subprocess.call(["/usr/bin/sandbox-exec", "-p", sb_prof] + export_cmd, env=clean_env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    else:
        rc = subprocess.call(export_cmd, env=clean_env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if rc != 0 or not os.path.isfile(bundle_file):
        sys.stderr.write("IMPORT_REJECT: Failed to export self-contained bundle from step-repo.git\n")
        sys.exit(70)

    q_bare = os.path.join(q_root, "receiver.git")
    subprocess.check_call(["git", "init", "--bare", "--quiet", q_bare], env=clean_env)
    subprocess.check_call(
        ["git", f"--git-dir={q_bare}", "fetch", "--quiet", "--no-tags", repo_real, f"{expected_base}:refs/heads/base"],
        env=clean_env,
    )
    subprocess.check_call(
        ["git", f"--git-dir={q_bare}", "bundle", "verify", "--quiet", bundle_file],
        env=clean_env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    subprocess.check_call(
        ["git", f"--git-dir={q_bare}", "fetch", "--quiet", "--no-tags", bundle_file, "refs/heads/step:refs/heads/imported"],
        env=clean_env,
    )
    subprocess.check_call(
        ["git", f"--git-dir={q_bare}", "fsck", "--strict", "--no-dangling"],
        env=clean_env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    pinned_oid = subprocess.check_output(
        ["git", f"--git-dir={q_bare}", "rev-parse", "--verify", "refs/heads/imported^{commit}"],
        env=clean_env,
        text=True,
    ).strip()

    if subprocess.call(["git", f"--git-dir={q_bare}", "merge-base", "--is-ancestor", expected_base, pinned_oid], env=clean_env) != 0:
        sys.stderr.write(f"IMPORT_REJECT: Imported tip {pinned_oid} does not descend from expected base {expected_base}!\n")
        sys.exit(71)

    subprocess.check_call(
        ["git", "-C", repo_real, "fetch", "--quiet", "--no-tags", q_bare, f"+{pinned_oid}:{ref_dest}"],
        env=clean_env,
    )
    print(pinned_oid)
finally:
    shutil.rmtree(q_root, ignore_errors=True)
PY
}

assert_registered_worktree() {
  REPO_REAL="$1"
  WT_REAL="$2"
  BASE_SHA="$3"
  TASKS_REL="${4:-}"
  python3 -B - "$REPO_REAL" "$WT_REAL" "$BASE_SHA" "$TASKS_REL" "$SCHEMA_PY" <<'PY'
import hashlib, importlib.util, json, os, subprocess, sys

repo_real, wt_real, base_sha, tasks_rel, schema_py = sys.argv[1:6]
spec = importlib.util.spec_from_file_location("bbx_schema", schema_py)
bbx_schema = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bbx_schema)

runs_root = os.path.realpath(os.path.expanduser("~/.gemini-codex-runs"))
if wt_real == repo_real or not wt_real.startswith(runs_root + os.sep):
    sys.stderr.write(f"WT_VERIFY_REJECT: 目录 [{wt_real}] 不是受管隔离克隆（严禁对宿主仓库直接执行 recast/commit）！\n")
    sys.exit(69)

common_raw = subprocess.check_output(["git", "-C", repo_real, "rev-parse", "--git-common-dir"], text=True).strip()
common_git = os.path.realpath(os.path.join(repo_real, common_raw))
key = hashlib.sha1(wt_real.encode("utf-8")).hexdigest()
meta_file = os.path.join(common_git, "gate-receipts", "worktrees", f"{key}.json")
if not os.path.isfile(meta_file):
    sys.stderr.write(f"WT_VERIFY_REJECT: 未找到克隆 [{wt_real}] 的宿主受管登记 ({meta_file})！\n")
    sys.exit(69)
meta = json.load(open(meta_file, encoding="utf-8"))
if meta.get("wt_real") != wt_real or meta.get("repo_real") != repo_real or meta.get("k_sha") != base_sha:
    sys.stderr.write(f"WT_VERIFY_REJECT: 登记基线 ({meta.get('k_sha')}) 或仓库与传入 ({base_sha}) 不匹配！\n")
    sys.exit(69)

if tasks_rel:
    try:
        raw_tasks = subprocess.check_output(["git", "-C", repo_real, "show", f"{base_sha}:{tasks_rel}"], text=True)
    except subprocess.CalledProcessError:
        sys.stderr.write(f"WT_VERIFY_REJECT: 无法从 {base_sha}:{tasks_rel} 读取任务包！\n")
        sys.exit(69)
    pkt = bbx_schema.parse_tasks_packet(raw_tasks)
    if not pkt["module_id"] or meta.get("module_id") != pkt["module_id"]:
        sys.stderr.write(
            f"WT_VERIFY_REJECT: 绑定模块 ('{meta.get('module_id')}') 与任务包 Module-ID ('{pkt['module_id']}') 不匹配！\n"
        )
        sys.exit(69)
PY
}

case "$ACTION" in
  create)
    REPO_DIR="${2:-}"
    RUN_ID="${3:-}"
    MODULE_ID="${4:-}"
    BASE_SHA="${5:-}"
    [ -d "$REPO_DIR" ] && [ -n "$RUN_ID" ] && [ -n "$MODULE_ID" ] && is_40_hex "$BASE_SHA" || {
      echo "Usage: $0 create <repo_dir> <run_id> <module_id> <40-char-base-sha> [--mode agile|strict] [--tasks <tasks_rel>] [--goal <text>]" >&2
      exit 64
    }
    shift 5
    MODE_OPT=""
    TASKS_OPT=""
    GOAL_OPT=""
    while [ "$#" -gt 0 ]; do
      case "$1" in
        --mode) MODE_OPT="${2:-}"; shift 2 ;;
        --tasks) TASKS_OPT="${2:-}"; shift 2 ;;
        --goal)
          [ "$#" -ge 2 ] || { echo "Missing text for --goal" >&2; exit 64; }
          GOAL_OPT="$2"
          shift 2
          ;;
        *) echo "Unknown option: $1" >&2; exit 64 ;;
      esac
    done

    REPO_REAL=$(realpath_py "$REPO_DIR")
    REPO_ID=$(python3 -c 'import hashlib, os, sys; print(os.path.basename(sys.argv[1]) + "-" + hashlib.sha1(sys.argv[1].encode()).hexdigest()[:8])' "$REPO_REAL")
    RUNS_ROOT=$(realpath_py "$HOME/.gemini-codex-runs")
    WT_PATH="$RUNS_ROOT/$REPO_ID/$RUN_ID/wt-$MODULE_ID"
    BRANCH="work/$RUN_ID/$MODULE_ID"

    git -C "$REPO_REAL" cat-file -e "${BASE_SHA}^{commit}"
    mkdir -p "$(dirname "$WT_PATH")"
    if [ -e "$WT_PATH" ]; then
      echo "Error: 隔离目录已存在 [$WT_PATH]，请先清理或使用新 run_id" >&2
      exit 65
    fi

    # Physical `--no-local` clone: zero shared object hardlinks and zero alternates!
    git clone --no-local --quiet "$REPO_REAL" "$WT_PATH"
    WT_REAL=$(realpath_py "$WT_PATH")
    git -C "$WT_REAL" checkout --quiet -B "$BRANCH" "$BASE_SHA"
    git -C "$WT_REAL" config user.name "${BBX_WORKER_GIT_NAME:-BBX Sol}"
    git -C "$WT_REAL" config user.email "${BBX_WORKER_GIT_EMAIL:-sol@bbx.local}"
    git -C "$WT_REAL" config commit.gpgsign false

    mkdir -p "$WT_REAL/.task-tmp"
    chmod 700 "$WT_REAL/.task-tmp"

    META_OUT=$(python3 -B - "$REPO_REAL" "$WT_REAL" "$BASE_SHA" "$MODULE_ID" "$RUN_ID" "$MODE_OPT" "$TASKS_OPT" "$GOAL_OPT" "$SCHEMA_PY" <<'PY'
import datetime as dt, hashlib, importlib.util, json, os, subprocess, sys

repo_real, wt_real, base_sha, mod_id, run_id, mode_opt, tasks_opt, goal_opt, schema_py = sys.argv[1:]
spec = importlib.util.spec_from_file_location("bbx_schema", schema_py)
bbx_schema = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bbx_schema)

ws_st = bbx_schema.get_workspace_state(repo_real, persist_migration=True)
eff_mode = mode_opt if mode_opt in ("agile", "strict") else (
    ws_st["governance_mode"] if ws_st["governance_mode"] in ("agile", "strict") else "agile"
)

allowed = ["**"]
protected = ["openspec/**"]
if tasks_opt:
    raw_t = subprocess.check_output(["git", "-C", repo_real, "show", f"{base_sha}:{tasks_opt}"], text=True)
    pkt = bbx_schema.parse_tasks_packet(raw_t)
    if pkt["allowed_scope"]:
        allowed = pkt["allowed_scope"]
    if pkt["protected_contracts"]:
        protected = pkt["protected_contracts"]

scope_file = os.path.join(wt_real, ".task-tmp", "scope.json")
with open(scope_file, "w", encoding="utf-8") as sf:
    json.dump({"allowed": allowed, "protected": protected}, sf, ensure_ascii=False, indent=2)

common_raw = subprocess.check_output(["git", "-C", repo_real, "rev-parse", "--git-common-dir"], text=True).strip()
common_git = os.path.realpath(os.path.join(repo_real, common_raw))
wt_meta_dir = os.path.join(common_git, "gate-receipts", "worktrees")
os.makedirs(wt_meta_dir, exist_ok=True)
key = hashlib.sha1(wt_real.encode("utf-8")).hexdigest()
record = {
    "wt_real": wt_real,
    "repo_real": repo_real,
    "common_git": common_git,
    "k_sha": base_sha,
    "expected_head_sha": base_sha,
    "module_id": mod_id,
    "run_id": run_id,
    "mode": eff_mode,
    "mode_epoch": ws_st.get("mode_epoch", 1),
    "tasks_rel": tasks_opt,
    "goal": goal_opt.replace("\r", "").replace("\n", "")[:240],
    "codex_session_id": None,
    "active_dispatch_id": None,
    "created_at": dt.datetime.now(dt.timezone.utc).isoformat(),
}
with open(os.path.join(wt_meta_dir, f"{key}.json"), "w", encoding="utf-8") as f:
    json.dump(record, f, indent=2)

idx_dir = os.path.join(bbx_schema.get_config_dir(), "wt-index")
os.makedirs(idx_dir, mode=0o700, exist_ok=True)
bbx_schema._atomic_write_json(os.path.join(idx_dir, f"{key}.json"), record)
print(json.dumps({"mode": eff_mode, "scope_file": scope_file}))
PY
    )
    EFF_MODE=$(printf '%s' "$META_OUT" | python3 -c 'import json,sys; print(json.load(sys.stdin)["mode"])')
    SCOPE_FILE=$(printf '%s' "$META_OUT" | python3 -c 'import json,sys; print(json.load(sys.stdin)["scope_file"])')

    init_step_repo_and_hooks "$REPO_REAL" "$WT_REAL" "$BASE_SHA" "$MODULE_ID" "$EFF_MODE" "$SCOPE_FILE"
    printf '%s\n' "$WT_REAL"
    ;;

  import-steps)
    REPO_DIR="${2:-}"
    WT_DIR="${3:-}"
    EXP_BASE="${4:-}"
    [ -d "$REPO_DIR" ] && [ -d "$WT_DIR" ] || {
      echo "Usage: $0 import-steps <repo_dir> <wt_dir> [expected_base_sha]" >&2
      exit 64
    }
    REPO_REAL=$(realpath_py "$REPO_DIR")
    WT_REAL=$(realpath_py "$WT_DIR")
    META_INFO=$(python3 -c '
import hashlib, json, os, subprocess, sys
repo_real, wt_real = sys.argv[1:3]
cg = os.path.realpath(os.path.join(repo_real, subprocess.check_output(["git", "-C", repo_real, "rev-parse", "--git-common-dir"], text=True).strip()))
m = json.load(open(os.path.join(cg, "gate-receipts", "worktrees", hashlib.sha1(wt_real.encode()).hexdigest() + ".json")))
print(json.dumps(m))
' "$REPO_REAL" "$WT_REAL")
    K_SHA=$(printf '%s' "$META_INFO" | python3 -c 'import json,sys; print(json.load(sys.stdin)["k_sha"])')
    MOD_ID=$(printf '%s' "$META_INFO" | python3 -c 'import json,sys; print(json.load(sys.stdin)["module_id"])')
    RUN_ID=$(printf '%s' "$META_INFO" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("run_id","run"))')
    assert_registered_worktree "$REPO_REAL" "$WT_REAL" "$K_SHA" ""
    BASE_CHECK="${EXP_BASE:-$K_SHA}"
    quarantine_import_step_repo "$REPO_REAL" "$WT_REAL" "$BASE_CHECK" "refs/bbx/imported/$RUN_ID/$MOD_ID"
    ;;

  recast)
    REPO_DIR="${2:-}"
    WT_DIR="${3:-}"
    K_SHA="${4:-}"
    TASKS_REL="${5:-}"
    [ -d "$REPO_DIR" ] && [ -d "$WT_DIR" ] && is_40_hex "$K_SHA" && [ -n "$TASKS_REL" ] || {
      echo "Usage: $0 recast <repo_dir> <wt_dir> <40-char-K-sha> <tasks_rel_path>" >&2
      exit 64
    }
    REPO_REAL=$(realpath_py "$REPO_DIR")
    WT_REAL=$(realpath_py "$WT_DIR")
    assert_registered_worktree "$REPO_REAL" "$WT_REAL" "$K_SHA" "$TASKS_REL"

    PKT_JSON=$(python3 -B "$SCHEMA_PY" parse-tasks --repo "$REPO_REAL" --ref "$K_SHA" --path "$TASKS_REL")
    MOD_ID=$(printf '%s' "$PKT_JSON" | python3 -c 'import json,sys; print(json.load(sys.stdin)["module_id"])')
    MODE_VAL=$(printf '%s' "$PKT_JSON" | python3 -c 'import json,sys; print(json.load(sys.stdin)["mode"])')
    HAS_ALLOWED=$(printf '%s' "$PKT_JSON" | python3 -c 'import json,sys; print(len(json.load(sys.stdin)["allowed_scope"]))')
    if [ "$HAS_ALLOWED" -eq 0 ]; then
      echo "Error: 无法从 ${K_SHA}:${TASKS_REL} 解析非空的 Allowed Scope 白名单" >&2
      exit 66
    fi

    # Archive any failed attempt commits into host `refs/bbx/recast-archive/<mod>/<ts>` before reset
    TS_TAG=$(date -u +%Y%m%dT%H%M%SZ)
    if [ -d "$WT_REAL/.task-tmp/step-repo.git" ]; then
      quarantine_import_step_repo "$REPO_REAL" "$WT_REAL" "$K_SHA" "refs/bbx/recast-archive/$MOD_ID/$TS_TAG" >/dev/null 2>&1 || true
    fi

    # Preserve recast-notes.md files across clean reset
    NOTES_TMP=$(mktemp -d "${TMPDIR:-/tmp}/bbx-recast-notes.XXXXXX")
    python3 - "$WT_REAL" "$NOTES_TMP" <<'PY'
import os, shutil, sys
wt, dst = sys.argv[1:3]
for dp, dns, fns in os.walk(wt):
    dns[:] = [d for d in dns if d not in (".git", ".task-tmp")]
    for fn in fns:
        if fn == "recast-notes.md":
            rel = os.path.relpath(os.path.join(dp, fn), wt)
            out = os.path.join(dst, rel)
            os.makedirs(os.path.dirname(out), exist_ok=True)
            shutil.copy2(os.path.join(dp, fn), out)
PY

    rm -rf "$WT_REAL/.task-tmp"
    git -C "$WT_REAL" reset --hard --quiet "$K_SHA"
    git -C "$WT_REAL" clean -fd --quiet

    python3 - "$NOTES_TMP" "$WT_REAL" <<'PY'
import os, shutil, sys
src, wt = sys.argv[1:3]
for dp, _, fns in os.walk(src):
    for fn in fns:
        rel = os.path.relpath(os.path.join(dp, fn), src)
        out = os.path.join(wt, rel)
        os.makedirs(os.path.dirname(out), exist_ok=True)
        shutil.copy2(os.path.join(dp, fn), out)
shutil.rmtree(src, ignore_errors=True)
PY

    mkdir -p "$WT_REAL/.task-tmp"
    SCOPE_FILE="$WT_REAL/.task-tmp/scope.json"
    printf '%s' "$PKT_JSON" | python3 -c '
import json, sys
p = json.load(sys.stdin)
json.dump({"allowed": p["allowed_scope"], "protected": p["protected_contracts"]}, open(sys.argv[1], "w"), indent=2)
' "$SCOPE_FILE"
    init_step_repo_and_hooks "$REPO_REAL" "$WT_REAL" "$K_SHA" "$MOD_ID" "$MODE_VAL" "$SCOPE_FILE"

    # Reset expected_head_sha and clear stale codex_session_id so fresh recast starts clean
    python3 -B - "$REPO_REAL" "$WT_REAL" "$K_SHA" "$SCHEMA_PY" <<'PY'
import hashlib, importlib.util, json, os, subprocess, sys
repo_real, wt_real, k_sha, schema_py = sys.argv[1:5]
spec = importlib.util.spec_from_file_location("bbx_schema", schema_py)
bbx_schema = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bbx_schema)
cg = os.path.realpath(os.path.join(repo_real, subprocess.check_output(["git", "-C", repo_real, "rev-parse", "--git-common-dir"], text=True).strip()))
key = hashlib.sha1(wt_real.encode("utf-8")).hexdigest()
for p in (os.path.join(cg, "gate-receipts", "worktrees", f"{key}.json"), os.path.join(bbx_schema.get_config_dir(), "wt-index", f"{key}.json")):
    if os.path.isfile(p):
        d = json.load(open(p, encoding="utf-8"))
        d["expected_head_sha"] = k_sha
        d["codex_session_id"] = None
        d["active_dispatch_id"] = None
        bbx_schema._atomic_write_json(p, d)
PY
    echo "[PLUGIN_EVENT:RECAST_ROUND] Reset HEAD and Allowed Scope in $WT_REAL back to K=$K_SHA"
    ;;

  commit-from-host)
    REPO_DIR="${2:-}"
    WT_DIR="${3:-}"
    K_SHA="${4:-}"
    TASKS_REL="${5:-}"
    MSG="${6:-}"
    [ -d "$REPO_DIR" ] && [ -d "$WT_DIR" ] && is_40_hex "$K_SHA" && [ -n "$TASKS_REL" ] || {
      echo "Usage: $0 commit-from-host <repo_dir> <wt_dir> <40-char-K-sha> <tasks_rel_path> [commit_msg]" >&2
      exit 64
    }
    REPO_REAL=$(realpath_py "$REPO_DIR")
    WT_REAL=$(realpath_py "$WT_DIR")
    assert_registered_worktree "$REPO_REAL" "$WT_REAL" "$K_SHA" "$TASKS_REL"

    # Save .task-tmp temporarily so git status/add ignores it without losing step-repo.git
    SAVED_TMP=$(mktemp -d "${TMPDIR:-/tmp}/bbx-saved-tmp.XXXXXX")
    if [ -d "$WT_REAL/.task-tmp" ]; then
      mv "$WT_REAL/.task-tmp" "$SAVED_TMP/task-tmp"
    fi
    restore_task_tmp() {
      if [ -d "$SAVED_TMP/task-tmp" ] && [ ! -d "$WT_REAL/.task-tmp" ]; then
        mv "$SAVED_TMP/task-tmp" "$WT_REAL/.task-tmp"
      fi
      rm -rf "$SAVED_TMP"
    }
    trap restore_task_tmp EXIT INT TERM

    NEW_SHA=$(python3 -B - "$REPO_REAL" "$WT_REAL" "$K_SHA" "$TASKS_REL" "$MSG" "$SCHEMA_PY" <<'PY'
import hashlib, importlib.util, json, os, shutil, subprocess, tempfile, sys

repo_real, wt_real, k_sha, tasks_rel, raw_msg, schema_py = sys.argv[1:7]
spec = importlib.util.spec_from_file_location("bbx_schema", schema_py)
bbx_schema = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bbx_schema)

raw_tasks = subprocess.check_output(["git", "-C", repo_real, "show", f"{k_sha}:{tasks_rel}"], text=True)
pkt = bbx_schema.parse_tasks_packet(raw_tasks)
allowed = pkt["allowed_scope"]
protected = pkt["protected_contracts"]
mod_id = pkt["module_id"]
mode_val = pkt["mode"] if pkt["mode"] in ("agile", "strict") else "strict"
if not allowed:
    sys.stderr.write(f"Error: 无法从 {k_sha}:{tasks_rel} 解析非空的 Allowed Scope 白名单\n")
    sys.exit(66)

status_raw = subprocess.check_output(
    ["git", "-C", wt_real, "-c", "core.quotepath=false", "status", "--porcelain", "-z", "--untracked-files=all"]
)
if not status_raw:
    sys.stderr.write("Error: 工作树无任何文件变更可提交\n")
    sys.exit(67)

tokens = status_raw.split(b"\x00")
to_stage = []
violations = []
i = 0
while i < len(tokens) and tokens[i]:
    entry = tokens[i].decode("utf-8", errors="replace")
    st = entry[:2]
    p1 = entry[3:]
    i += 1
    paths_here = [p1]
    if "R" in st or "C" in st:
        p0 = tokens[i].decode("utf-8", errors="replace")
        i += 1
        paths_here.append(p0)
    if st == "??" and os.path.basename(p1) == "recast-notes.md":
        continue
    for p in paths_here:
        ok, reason = bbx_schema.check_path_scope(p, allowed, protected)
        if not ok:
            violations.append(f"SCOPE_VIOLATION: 工作树修改了越界或受保护文件 [{p}] ({reason})")
        else:
            to_stage.append(p)

if violations:
    for v in violations:
        sys.stderr.write(v + "\n")
    sys.exit(68)

if not to_stage:
    sys.stderr.write("Error: 工作树在 Allowed Scope 白名单内无有效变更可提交\n")
    sys.exit(67)

subprocess.check_call(["git", "-C", wt_real, "add", "-A", "--"] + sorted(set(to_stage)))
if subprocess.call(["git", "-C", wt_real, "diff", "--cached", "--quiet"]) == 0:
    sys.stderr.write("Error: 工作树暂存区无有效变更可提交\n")
    sys.exit(67)

commit_msg = raw_msg.strip() if raw_msg.strip() else (
    f"feat({mod_id}): implement module contract\n\n"
    f"Intent: Complete approved contract scope for {mod_id}\n"
    f"Approach: Implement scoped module changes within declared boundaries\n"
    f"Verify: {pkt['mod_gate_cmd'] or 'host gate verification'}\n\n"
    f"BBX-Mode: {mode_val}\n"
    f"BBX-Module: {mod_id}\n"
    f"BBX-Role: worker"
)

w_name = os.environ.get("BBX_WORKER_GIT_NAME", bbx_schema.DEFAULT_WORKER_NAME)
w_email = os.environ.get("BBX_WORKER_GIT_EMAIL", bbx_schema.DEFAULT_WORKER_EMAIL)
env = {
    **os.environ,
    "GIT_AUTHOR_NAME": w_name,
    "GIT_AUTHOR_EMAIL": w_email,
    "GIT_COMMITTER_NAME": w_name,
    "GIT_COMMITTER_EMAIL": w_email,
}
subprocess.check_call(
    ["git", "-C", wt_real, "-c", "core.hooksPath=/dev/null", "commit", "--no-gpg-sign", "--quiet", "-m", commit_msg],
    env=env,
)
head_sha = subprocess.check_output(["git", "-C", wt_real, "rev-parse", "HEAD"], text=True).strip()

# Quarantine-import commit into host repo so host gates can inspect fixed SHA without shared objects
q_dir = tempfile.mkdtemp(prefix="bbx-host-commit-")
try:
    bfile = os.path.join(q_dir, "c.bundle")
    subprocess.check_call(["git", "-C", wt_real, "-c", "core.hooksPath=/dev/null", "bundle", "create", bfile, "HEAD"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    cg = os.path.realpath(os.path.join(repo_real, subprocess.check_output(["git", "-C", repo_real, "rev-parse", "--git-common-dir"], text=True).strip()))
    key = hashlib.sha1(wt_real.encode("utf-8")).hexdigest()
    meta_p = os.path.join(cg, "gate-receipts", "worktrees", f"{key}.json")
    meta = json.load(open(meta_p, encoding="utf-8"))
    run_id = meta.get("run_id", "host")
    subprocess.check_call(["git", "-C", repo_real, "fetch", "--quiet", "--no-tags", bfile, f"+HEAD:refs/bbx/work/{run_id}/{mod_id}"])
    meta["expected_head_sha"] = head_sha
    bbx_schema._atomic_write_json(meta_p, meta)
    idx_p = os.path.join(bbx_schema.get_config_dir(), "wt-index", f"{key}.json")
    if os.path.isfile(idx_p):
        bbx_schema._atomic_write_json(idx_p, meta)
finally:
    shutil.rmtree(q_dir, ignore_errors=True)

print(head_sha)
PY
    )
    restore_task_tmp
    trap - EXIT INT TERM
    if [ -d "$WT_REAL/.task-tmp/step-repo.git" ]; then
      git -C "$WT_REAL" -c core.hooksPath=/dev/null push --quiet "$WT_REAL/.task-tmp/step-repo.git" "+$NEW_SHA:refs/heads/step" 2>/dev/null || true
    fi
    printf '%s\n' "$NEW_SHA"
    ;;

  land-agile)
    REPO_DIR="${2:-}"
    WT_DIR="${3:-}"
    DISPATCH_FILE="${4:-}"
    RECEIPT_FILE="${5:-}"
    [ -d "$REPO_DIR" ] && [ -d "$WT_DIR" ] && [ -f "$DISPATCH_FILE" ] && [ -f "$RECEIPT_FILE" ] || {
      echo "Usage: $0 land-agile <repo_dir> <wt_dir> <dispatch_file> <receipt_file> [--tasks <tasks_rel>] [--cleanup]" >&2
      exit 64
    }
    shift 5
    TASKS_OPT=""
    DO_CLEANUP=0
    while [ "$#" -gt 0 ]; do
      case "$1" in
        --tasks) TASKS_OPT="${2:-}"; shift 2 ;;
        --cleanup) DO_CLEANUP=1; shift ;;
        *) echo "Unknown option: $1" >&2; exit 64 ;;
      esac
    done

    REPO_REAL=$(realpath_py "$REPO_DIR")
    WT_REAL=$(realpath_py "$WT_DIR")
    BASE_SHA=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["base_sha"])' "$DISPATCH_FILE")
    EXP_HEAD=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["expected_head_sha"])' "$DISPATCH_FILE")
    MOD_ID=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["module_id"])' "$DISPATCH_FILE")
    DISP_ID=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["dispatch_id"])' "$DISPATCH_FILE")

    assert_registered_worktree "$REPO_REAL" "$WT_REAL" "$BASE_SHA" "$TASKS_OPT"

    # 1. Quarantined single-OID import from step-repo.git
    PINNED_OID=$(quarantine_import_step_repo "$REPO_REAL" "$WT_REAL" "$EXP_HEAD" "refs/bbx/candidates/$DISP_ID")

    # 2. Verify receipt binding, single-parent chain, Deny-Overrides scope, micro-card commits, and read-only gate
    python3 -B - "$REPO_REAL" "$WT_REAL" "$DISPATCH_FILE" "$RECEIPT_FILE" "$PINNED_OID" "$TASKS_OPT" "$SCHEMA_PY" "$RO_CHECK_SH" <<'PY'
import datetime as dt, hashlib, importlib.util, json, os, shutil, subprocess, tempfile, sys

repo_real, wt_real, disp_file, rec_file, pinned_oid, tasks_opt, schema_py, ro_check_sh = sys.argv[1:9]
spec = importlib.util.spec_from_file_location("bbx_schema", schema_py)
bbx_schema = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bbx_schema)

disp = bbx_schema.validate_dispatch_envelope(json.load(open(disp_file, encoding="utf-8")), repo_dir=repo_real)
if disp["mode"] != "agile":
    sys.stderr.write("LAND_AGILE_REJECT: dispatch mode is not 'agile'\n")
    sys.exit(70)

cg = os.path.realpath(os.path.join(repo_real, subprocess.check_output(["git", "-C", repo_real, "rev-parse", "--git-common-dir"], text=True).strip()))
receipts_root = os.path.join(cg, "gate-receipts")
os.makedirs(os.path.join(receipts_root, "landed"), exist_ok=True)
landed_marker = os.path.join(receipts_root, "landed", f"{disp['dispatch_id']}.json")


def exit_if_landed():
    if not os.path.isfile(landed_marker):
        return
    prev = json.load(open(landed_marker, encoding="utf-8"))
    if pinned_oid in (prev.get("source_oid"), prev.get("landed_oid")):
        print(f"LANDED_AGILE={prev['landed_oid']}")
        sys.exit(0)
    sys.stderr.write("LAND_AGILE_REJECT: dispatch_id already landed with a different OID!\n")
    sys.exit(71)


exit_if_landed()

# Verify incremental single-parent commits from expected_head_sha -> pinned_oid AND full chain from base_sha
delta_commits = bbx_schema.verify_single_parent_chain(repo_real, disp["expected_head_sha"], pinned_oid, allow_empty=False)
full_commits = bbx_schema.verify_single_parent_chain(repo_real, disp["base_sha"], pinned_oid, allow_empty=False)

rec = json.load(open(rec_file, encoding="utf-8"))
if rec.get("state") != "completed":
    sys.stderr.write(f"LAND_AGILE_REJECT: receipt state is {rec.get('state')!r}, only 'completed' can land!\n")
    sys.exit(72)
bbx_schema.validate_receipt_envelope(
    rec,
    expected_dispatch=disp,
    pinned_tip_oid=pinned_oid,
    actual_new_commits=delta_commits,
)

# Verify any declared regression_tests actually exist in pinned_oid tree
for rt in rec.get("regression_tests") or []:
    tf = bbx_schema.normalize_rel_repo_path(rt["test_file"])
    if subprocess.call(["git", "-C", repo_real, "cat-file", "-e", f"{pinned_oid}:{tf}"], stderr=subprocess.DEVNULL) != 0:
        sys.stderr.write(f"LAND_AGILE_REJECT: declared regression test '{tf}' is missing from committed tree!\n")
        sys.exit(73)

# Frozen scope rules from tasks_opt if present, else frozen dispatch record in host ledger
allowed = disp["scope"]["allowed"]
protected = disp["scope"]["protected"]
gate_cmd = ""
if tasks_opt:
    raw_t = subprocess.check_output(["git", "-C", repo_real, "show", f"{disp['base_sha']}:{tasks_opt}"], text=True)
    pkt = bbx_schema.parse_tasks_packet(raw_t)
    allowed = pkt["allowed_scope"] or allowed
    protected = pkt["protected_contracts"] or protected
    gate_cmd = pkt["mod_gate_cmd"] or pkt["full_gate_cmd"]
else:
    host_disp_p = os.path.join(receipts_root, "dispatches", f"{disp['dispatch_id']}.json")
    if os.path.isfile(host_disp_p):
        hd = json.load(open(host_disp_p, encoding="utf-8"))
        allowed = hd.get("scope", {}).get("allowed") or allowed
        protected = hd.get("scope", {}).get("protected") or protected
        gate_cmd = hd.get("gate_cmd") or ""

def audit_landing_chain(base_oid, tip_oid, commits):
    result = bbx_schema.audit_commit_chain(
        repo_real, base_oid, tip_oid, allowed, protected, fail_on_smells=True
    )
    if not result["ok"]:
        sys.stderr.write("LAND_AGILE_REJECT: Scope or stub audit failed:\n  " + "\n  ".join(result["violations"]) + "\n")
        sys.exit(74)

    bbx_schema.validate_commit_range_schema(
        repo_real,
        commits,
        expected_module=disp["module_id"],
        expected_mode="agile",
        require_agent_author=True,
    )
    return result


def run_readonly_gate(tip_oid):
    # Only run commands from the frozen host records.
    if not gate_cmd:
        return
    ro_tmp = tempfile.mkdtemp(prefix="bbx-agile-ro-")
    try:
        with subprocess.Popen(["git", "-C", repo_real, "archive", tip_oid], stdout=subprocess.PIPE) as archive:
            tar_status = subprocess.call(["tar", "-x", "-C", ro_tmp], stdin=archive.stdout)
            archive.stdout.close()
        if archive.returncode or tar_status:
            sys.stderr.write("LAND_AGILE_REJECT: Could not extract the gate snapshot!\n")
            sys.exit(75)
        if subprocess.call([ro_check_sh, ro_tmp, gate_cmd]) != 0:
            sys.stderr.write("LAND_AGILE_REJECT: Host Seatbelt read-only gate failed!\n")
            sys.exit(75)
    finally:
        subprocess.call(["chmod", "-R", "u+w", ro_tmp], stderr=subprocess.DEVNULL)
        shutil.rmtree(ro_tmp, ignore_errors=True)


def write_landing_review(base_oid, tip_oid, commits):
    os.makedirs(os.path.join(receipts_root, "reviews"), exist_ok=True)
    bbx_schema._atomic_write_json(
        os.path.join(receipts_root, "reviews", f"{tip_oid}.json"),
        {
            "schema_version": 3,
            "mode": "agile",
            "module_id": disp["module_id"],
            "dispatch_id": disp["dispatch_id"],
            "b0_sha": base_oid,
            "module_sha": tip_oid,
            "commits": commits,
            "verdict": "PASS",
            "verified_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        },
    )


def land_conflict(reason):
    sys.stderr.write(f"LAND_AGILE_CONFLICT: Overlapping files with advanced main: {reason}\n")
    sys.exit(77)


def replay_landing_chain(cur_main, commits, squad_paths):
    git = ["git", "-C", repo_real]
    source_parent = disp["base_sha"]
    ancestry = subprocess.run([*git, "merge-base", "--is-ancestor", source_parent, cur_main])
    if ancestry.returncode == 1:
        land_conflict(f"base {source_parent} is not an ancestor of main {cur_main}")
    ancestry.check_returncode()
    trunk_paths = {path for _, _, path in bbx_schema._diff_trees_all_entries(repo_real, source_parent, cur_main)}
    overlap = sorted(trunk_paths & squad_paths)
    if overlap:
        land_conflict(", ".join(overlap))

    tip_oid = cur_main
    replayed = []
    for commit in commits:
        merged = subprocess.run(
            [*git, "merge-tree", "--write-tree", f"--merge-base={source_parent}", "--name-only",
             "--no-messages", "-z", tip_oid, commit],
            stdout=subprocess.PIPE,
        )
        tree_oid, _, conflicts = merged.stdout.partition(b"\0")
        if merged.returncode == 1:
            paths = sorted(os.fsdecode(path) for path in conflicts.split(b"\0") if path)
            land_conflict(", ".join(paths) or f"merge-tree conflict replaying {commit}")
        merged.check_returncode()

        headers, _, message = subprocess.check_output([*git, "cat-file", "commit", commit]).partition(b"\n\n")
        fields = dict(line.split(b" ", 1) for line in headers.split(b"\n") if not line.startswith(b" "))
        author_name, author_ident = fields[b"author"].rsplit(b" <", 1)
        author_email, author_date = author_ident.rsplit(b"> ", 1)
        committer_date = fields[b"committer"].rsplit(b"> ", 1)[1]
        encoding = os.fsdecode(fields.get(b"encoding", b"UTF-8"))
        env = {
            **os.environ,
            "GIT_AUTHOR_NAME": os.fsdecode(author_name),
            "GIT_AUTHOR_EMAIL": os.fsdecode(author_email),
            "GIT_AUTHOR_DATE": os.fsdecode(author_date),
            "GIT_COMMITTER_NAME": os.environ.get("BBX_WORKER_GIT_NAME", bbx_schema.DEFAULT_WORKER_NAME),
            "GIT_COMMITTER_EMAIL": os.environ.get("BBX_WORKER_GIT_EMAIL", bbx_schema.DEFAULT_WORKER_EMAIL),
            "GIT_COMMITTER_DATE": os.fsdecode(committer_date),
        }
        tip_oid = subprocess.check_output(
            [*git, "-c", f"i18n.commitEncoding={encoding}", "commit-tree", "--no-gpg-sign",
             tree_oid.decode("ascii"), "-p", tip_oid],
            input=message,
            env=env,
        ).decode("ascii").strip()
        replayed.append(tip_oid)
        source_parent = commit
    return tip_oid, replayed


audit_res = audit_landing_chain(disp["base_sha"], pinned_oid, full_commits)
run_readonly_gate(pinned_oid)
write_landing_review(disp["base_sha"], pinned_oid, full_commits)

# Acquire shared workspace+policy lock and verify 5-tuple before advancing refs/heads/main!
key = hashlib.sha1(wt_real.encode("utf-8")).hexdigest()
wt_meta = json.load(open(os.path.join(receipts_root, "worktrees", f"{key}.json"), encoding="utf-8"))
expected_epoch = int(wt_meta.get("mode_epoch", 1))

with bbx_schema.acquire_shared_locks(repo_real):
    exit_if_landed()
    st_data = bbx_schema._load_state_unlocked()
    cur_st = bbx_schema.normalize_workspace_entry((st_data.get("workspaces") or {}).get(repo_real), repo_real)
    if cur_st["paused"] or cur_st["governance_mode"] != "agile":
        sys.stderr.write(
            f"LAND_AGILE_REJECT: Workspace state changed to governance={cur_st['governance_mode']} paused={cur_st['paused']}!\n"
        )
        sys.exit(76)
    if int(cur_st["mode_epoch"]) != expected_epoch:
        sys.stderr.write(
            f"LAND_AGILE_REJECT: mode_epoch changed ({expected_epoch} -> {cur_st['mode_epoch']}); re-verify required!\n"
        )
        sys.exit(76)

    cur_main = subprocess.check_output(["git", "-C", repo_real, "rev-parse", "--verify", "refs/heads/main"], text=True).strip()
    landed_oid = pinned_oid
    if cur_main != disp["base_sha"]:
        landed_oid, replayed = replay_landing_chain(cur_main, full_commits, set(audit_res["touched_paths"]))
        audit_landing_chain(cur_main, landed_oid, replayed)
        run_readonly_gate(landed_oid)
        write_landing_review(cur_main, landed_oid, replayed)

    sym_head = ""
    try:
        sym_head = subprocess.check_output(["git", "-C", repo_real, "symbolic-ref", "-q", "HEAD"], text=True).strip()
    except subprocess.CalledProcessError:
        sym_head = ""

    if sym_head != "refs/heads/main":
        # Safe ref-only CAS: NEVER touches whatever other branch the user has checked out!
        subprocess.check_call(["git", "-C", repo_real, "update-ref", "refs/heads/main", landed_oid, cur_main])
    else:
        head_now = subprocess.check_output(["git", "-C", repo_real, "rev-parse", "HEAD"], text=True).strip()
        dirty = subprocess.check_output(
            ["git", "-C", repo_real, "--no-optional-locks", "status", "--porcelain", "--untracked-files=normal"],
            text=True,
        ).strip()
        if head_now != cur_main or dirty:
            subprocess.check_call(["git", "-C", repo_real, "update-ref", f"refs/bbx/ready/{landed_oid}", landed_oid])
            sys.stderr.write(
                f"LAND_AGILE_STAGED: Checked-out main has uncommitted changes; staged verified candidate at refs/bbx/ready/{landed_oid}\n"
            )
            sys.exit(78)
        subprocess.check_call(["git", "-C", repo_real, "merge", "--ff-only", "--quiet", landed_oid])

    marker = {"dispatch_id": disp["dispatch_id"], "landed_oid": landed_oid, "base_sha": disp["base_sha"]}
    if cur_main != disp["base_sha"]:
        marker.update(source_oid=pinned_oid, rebased_onto=cur_main)
    bbx_schema._atomic_write_json(landed_marker, marker)

print(f"LANDED_AGILE={landed_oid}")
PY
    if [ "$DO_CLEANUP" -eq 1 ]; then
      "$0" cleanup "$REPO_REAL" "$WT_REAL"
    fi
    ;;

  cleanup)
    REPO_DIR="${2:-}"
    WT_DIR="${3:-}"
    [ -d "$REPO_DIR" ] && [ -n "$WT_DIR" ] || {
      echo "Usage: $0 cleanup <repo_dir> <wt_dir>" >&2
      exit 64
    }
    REPO_REAL=$(realpath_py "$REPO_DIR")
    RUNS_ROOT=$(realpath_py "$HOME/.gemini-codex-runs")
    if [ -e "$WT_DIR" ]; then
      WT_REAL=$(realpath_py "$WT_DIR")
      case "$WT_REAL" in
        "$RUNS_ROOT"/*)
          if [ "$WT_REAL" != "$REPO_REAL" ]; then
            chmod -R u+w "$WT_REAL" 2>/dev/null || true
            rm -rf "$WT_REAL"
          fi
          ;;
        *)
          echo "CLEANUP_DENY: Refusing to remove path outside $RUNS_ROOT: $WT_REAL" >&2
          exit 69
          ;;
      esac
      python3 -B - "$WT_REAL" "$SCHEMA_PY" <<'PY'
import hashlib, importlib.util, os, sys
wt_real, schema_py = sys.argv[1:3]
spec = importlib.util.spec_from_file_location("bbx_schema", schema_py)
bbx_schema = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bbx_schema)
key = hashlib.sha1(wt_real.encode("utf-8")).hexdigest()
idx_p = os.path.join(bbx_schema.get_config_dir(), "wt-index", f"{key}.json")
if os.path.exists(idx_p):
    os.unlink(idx_p)
PY
    fi
    git -C "$REPO_REAL" worktree prune 2>/dev/null || true
    ;;

  *)
    echo "Usage: $0 {create|import-steps|recast|commit-from-host|land-agile|cleanup} ..." >&2
    exit 64
    ;;
esac
