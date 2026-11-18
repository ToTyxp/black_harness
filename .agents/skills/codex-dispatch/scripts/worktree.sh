#!/usr/bin/env sh
# 原生 git worktree 轻量封装：为每个 Codex 黑箱任务提供物理隔离的工作目录与分支
# 用法:
#   ./worktree.sh create <change-id> [base-ref]
#   ./worktree.sh list
#   ./worktree.sh cleanup <change-id>

set -eu

REPO_ROOT=$(git rev-parse --show-toplevel)
ACTION="${1:-}"
CHANGE_ID="${2:-}"
BASE_REF="${3:-HEAD}"

case "$ACTION" in
  create)
    [ -n "$CHANGE_ID" ] || { echo "Usage: $0 create <change-id> [base-ref]" >&2; exit 1; }
    WT_PATH="$REPO_ROOT/.worktrees/$CHANGE_ID"
    BRANCH="codex/$CHANGE_ID"
    mkdir -p "$REPO_ROOT/.worktrees"
    if [ -d "$WT_PATH" ]; then
      echo "Worktree already exists: $WT_PATH ($BRANCH)"
    elif git show-ref --verify --quiet "refs/heads/$BRANCH"; then
      git worktree add "$WT_PATH" "$BRANCH"
    else
      git worktree add -b "$BRANCH" "$WT_PATH" "$BASE_REF"
    fi
    printf '%s\n' "$WT_PATH"
    ;;
  list)
    git worktree list
    ;;
  cleanup)
    [ -n "$CHANGE_ID" ] || { echo "Usage: $0 cleanup <change-id>" >&2; exit 1; }
    WT_PATH="$REPO_ROOT/.worktrees/$CHANGE_ID"
    BRANCH="codex/$CHANGE_ID"
    if [ -d "$WT_PATH" ]; then
      git worktree remove --force "$WT_PATH"
    fi
    if git show-ref --verify --quiet "refs/heads/$BRANCH"; then
      git branch -d "$BRANCH" || echo "提示: 分支 $BRANCH 尚未合并，保留分支引用（如需强删请执行 git branch -D $BRANCH）"
    fi
    ;;
  *)
    echo "Usage: $0 {create|list|cleanup} [change-id] [base-ref]" >&2
    exit 1
    ;;
esac
