# Sourced by worktree.sh for the legacy host commit command.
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
