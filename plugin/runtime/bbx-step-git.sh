#!/usr/bin/env sh
# Sandbox-compatible local step Git wrapper for Codex workers.
# Because Codex `workspace-write` Seatbelt locks `<wt>/.git` read-only to prevent RCE,
# workers record fast 0.01s atomic commits inside `<wt>/.task-tmp/step-repo.git` while
# using `<wt>` as work-tree, with local pre-commit & commit-msg schema hooks active.

set -eu

WT_ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
STEP_GIT="$WT_ROOT/.task-tmp/step-repo.git"

if [ ! -d "$STEP_GIT" ]; then
  echo "BBX_STEP_GIT_ERR: Missing step repository at $STEP_GIT" >&2
  exit 65
fi

SUB="${1:-}"
if [ "$SUB" = "export-bundle" ]; then
  OUT_BUNDLE="${2:-$WT_ROOT/.task-tmp/step-commits.bundle}"
  rm -f "$OUT_BUNDLE"
  git --git-dir="$STEP_GIT" bundle create "$OUT_BUNDLE" HEAD >/dev/null
  printf '%s\n' "$OUT_BUNDLE"
  exit 0
fi

exec git --git-dir="$STEP_GIT" --work-tree="$WT_ROOT" "$@"
