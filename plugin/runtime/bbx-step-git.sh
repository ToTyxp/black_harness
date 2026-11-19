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

locked_git() {
  python3 -B -c '
import fcntl, os, sys
path, *command = sys.argv[1:]
fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
fcntl.flock(fd, fcntl.LOCK_EX)
os.set_inheritable(fd, True)
os.execvp(command[0], command)
' "$STEP_GIT/.bbx-step.lock" git --git-dir="$STEP_GIT" "$@"
}

SUB="${1:-}"
if [ "$SUB" = "export-bundle" ]; then
  OUT_BUNDLE="${2:-$WT_ROOT/.task-tmp/step-commits.bundle}"
  locked_git bundle create "$OUT_BUNDLE" HEAD >/dev/null
  printf '%s\n' "$OUT_BUNDLE"
  exit 0
fi

locked_git --work-tree="$WT_ROOT" "$@"
