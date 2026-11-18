#!/usr/bin/env sh
# 唯一工作树管理器：将工作树置于 $HOME/.gemini-codex-runs/ 独立隔离池（严禁置于 /tmp 或宿主仓内）
# 用法:
#   worktree.sh create <repo_dir> <run_id> <module_id> <K_sha>
#   worktree.sh recast <repo_dir> <wt_dir> <K_sha> <tasks_rel_path>
#   worktree.sh commit-from-host <repo_dir> <wt_dir> <K_sha> <tasks_rel_path> [commit_msg]
#   worktree.sh cleanup <repo_dir> <wt_dir>

set -eu

ACTION="${1:-}"

is_40_hex() {
  printf '%s' "$1" | grep -Eq '^[0-9a-f]{40}$'
}

realpath_py() {
  python3 -c 'import os, sys; print(os.path.realpath(os.path.expanduser(sys.argv[1])))' "$1"
}

extract_allowed_files() {
  REPO_REAL="$1"
  K_SHA="$2"
  TASKS_REL="$3"
  git -C "$REPO_REAL" show "${K_SHA}:${TASKS_REL}" | awk '
    /^### Allowed Files/ { in_a=1; next }
    /^### / || /^## / { in_a=0 }
    in_a && /^- / {
      gsub(/\140/, "");
      sub(/^- +/, "");
      sub(/ +$/, "");
      if (length($0) > 0 && $0 !~ /^</) print $0
    }
  '
}

case "$ACTION" in
  create)
    REPO_DIR="${2:-}"
    RUN_ID="${3:-}"
    MODULE_ID="${4:-}"
    K_SHA="${5:-}"
    [ -d "$REPO_DIR" ] && [ -n "$RUN_ID" ] && [ -n "$MODULE_ID" ] && is_40_hex "$K_SHA" || {
      echo "Usage: $0 create <repo_dir> <run_id> <module_id> <40-char-K-sha>" >&2
      exit 64
    }
    REPO_REAL=$(realpath_py "$REPO_DIR")
    REPO_ID=$(python3 -c 'import hashlib, os, sys; print(os.path.basename(sys.argv[1]) + "-" + hashlib.sha1(sys.argv[1].encode()).hexdigest()[:8])' "$REPO_REAL")
    RUNS_ROOT=$(realpath_py "$HOME/.gemini-codex-runs")
    WT_PATH="$RUNS_ROOT/$REPO_ID/$RUN_ID/wt-$MODULE_ID"
    BRANCH="work/$RUN_ID/$MODULE_ID"

    git -C "$REPO_REAL" cat-file -e "${K_SHA}^{commit}"
    mkdir -p "$(dirname "$WT_PATH")"
    if [ -d "$WT_PATH" ]; then
      echo "Error: 工作树已存在 [$WT_PATH]，请先清理或使用新 run_id" >&2
      exit 65
    fi
    git -C "$REPO_REAL" worktree add --quiet -B "$BRANCH" "$WT_PATH" "$K_SHA"
    WT_REAL=$(realpath_py "$WT_PATH")
    mkdir -p "$WT_REAL/.task-tmp"

    # 在宿主 .git/gate-receipts/worktrees 下持久化绑定 (WT_REAL -> K_SHA, MODULE_ID)，防止 commit 后升档账本键名偏移
    python3 - "$REPO_REAL" "$WT_REAL" "$K_SHA" "$MODULE_ID" <<'PY'
import datetime as dt, hashlib, json, os, subprocess, sys
repo_real, wt_real, k_sha, mod_id = sys.argv[1:5]
common_git = os.path.realpath(
    os.path.join(repo_real, subprocess.check_output(["git", "-C", repo_real, "rev-parse", "--git-common-dir"], text=True).strip())
)
wt_meta_dir = os.path.join(common_git, "gate-receipts", "worktrees")
os.makedirs(wt_meta_dir, exist_ok=True)
key = hashlib.sha1(wt_real.encode("utf-8")).hexdigest()
with open(os.path.join(wt_meta_dir, f"{key}.json"), "w", encoding="utf-8") as f:
    json.dump({
        "wt_real": wt_real,
        "k_sha": k_sha,
        "module_id": mod_id,
        "created_at": dt.datetime.now(dt.timezone.utc).isoformat(),
    }, f, indent=2)
PY
    printf '%s\n' "$WT_REAL"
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
    ALLOWED_FILES=$(extract_allowed_files "$REPO_REAL" "$K_SHA" "$TASKS_REL")
    if [ -z "$ALLOWED_FILES" ]; then
      echo "Error: 无法从 ${K_SHA}:${TASKS_REL} 解析非空的 Allowed Files 白名单" >&2
      exit 66
    fi
    # 先将工作树 HEAD 与暂存区重置回 K_SHA（保留未跟踪的双极复盘笔记 recast-notes.md）
    git -C "$WT_REAL" reset --quiet "$K_SHA"
    for allow in $ALLOWED_FILES; do
      if git -C "$REPO_REAL" cat-file -e "${K_SHA}:${allow}" 2>/dev/null; then
        git -C "$WT_REAL" checkout "$K_SHA" -- "$allow"
      else
        rm -f "$WT_REAL/$allow"
      fi
    done
    mkdir -p "$WT_REAL/.task-tmp"
    echo "[PLUGIN_EVENT:RECAST_ROUND] Reset HEAD and Allowed Files in $WT_REAL back to K=$K_SHA"
    ;;

  commit-from-host)
    REPO_DIR="${2:-}"
    WT_DIR="${3:-}"
    K_SHA="${4:-}"
    TASKS_REL="${5:-}"
    MSG="${6:-feat: module implementation}"
    [ -d "$REPO_DIR" ] && [ -d "$WT_DIR" ] && is_40_hex "$K_SHA" && [ -n "$TASKS_REL" ] || {
      echo "Usage: $0 commit-from-host <repo_dir> <wt_dir> <40-char-K-sha> <tasks_rel_path> [commit_msg]" >&2
      exit 64
    }
    REPO_REAL=$(realpath_py "$REPO_DIR")
    WT_REAL=$(realpath_py "$WT_DIR")

    ALLOWED_FILES=$(extract_allowed_files "$REPO_REAL" "$K_SHA" "$TASKS_REL")
    if [ -z "$ALLOWED_FILES" ]; then
      echo "Error: 无法从 ${K_SHA}:${TASKS_REL} 解析非空的 Allowed Files 白名单" >&2
      exit 66
    fi

    rm -rf "$WT_REAL/.task-tmp"
    STATUS_LINES=$(git -C "$WT_REAL" -c core.quotepath=false status --porcelain --untracked-files=all)
    if [ -z "$STATUS_LINES" ]; then
      echo "Error: 工作树无任何文件变更可提交" >&2
      exit 67
    fi

    VIOLATION=0
    IFS='
'
    for line in $STATUS_LINES; do
      [ -n "$line" ] || continue
      st=$(printf '%s' "$line" | cut -c1-2)
      p=$(printf '%s' "$line" | cut -c4-)
      if [ "$st" = "??" ] && [ "$(basename "$p")" = "recast-notes.md" ]; then
        continue
      fi
      OK=0
      unset IFS
      for allow in $ALLOWED_FILES; do
        if [ "$p" = "$allow" ]; then
          OK=1
          break
        fi
      done
      IFS='
'
      if [ "$OK" -eq 0 ]; then
        echo "SCOPE_VIOLATION: 工作树修改了白名单外文件 [$p]" >&2
        VIOLATION=1
      fi
    done
    unset IFS
    [ "$VIOLATION" -eq 0 ] || exit 68

    for allow in $ALLOWED_FILES; do
      git -C "$WT_REAL" add -A -- "$allow" 2>/dev/null || true
    done
    if git -C "$WT_REAL" diff --cached --quiet; then
      echo "Error: 工作树在 Allowed Files 白名单内无有效变更可提交" >&2
      exit 67
    fi
    git -C "$WT_REAL" commit --no-gpg-sign --quiet -m "$MSG"
    mkdir -p "$WT_REAL/.task-tmp"
    git -C "$WT_REAL" rev-parse HEAD
    ;;

  cleanup)
    REPO_DIR="${2:-}"
    WT_DIR="${3:-}"
    [ -d "$REPO_DIR" ] && [ -n "$WT_DIR" ] || {
      echo "Usage: $0 cleanup <repo_dir> <wt_dir>" >&2
      exit 64
    }
    if [ -d "$WT_DIR" ]; then
      chmod -R u+w "$WT_DIR" 2>/dev/null || true
      git -C "$REPO_DIR" worktree remove --force "$WT_DIR"
    fi
    git -C "$REPO_DIR" worktree prune
    ;;

  *)
    echo "Usage: $0 {create|recast|commit-from-host|cleanup} ..." >&2
    exit 64
    ;;
esac
