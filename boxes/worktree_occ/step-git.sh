#!/bin/sh
set -eu
worktree=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd -P)
exec git -C "$worktree" --git-dir="$worktree/.task-tmp/step-repo.git" --work-tree="$worktree" "$@"
