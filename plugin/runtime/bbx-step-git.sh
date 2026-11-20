#!/usr/bin/env sh
# Sandbox-compatible local step Git wrapper for Codex workers.
# Because Codex `workspace-write` Seatbelt locks `<wt>/.git` read-only to prevent RCE,
# workers record fast 0.01s atomic commits inside `<wt>/.task-tmp/step-repo.git` while
# using `<wt>` as work-tree, with local pre-commit & commit-msg schema hooks active.

set -eu

WT_ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
STEP_GIT="$WT_ROOT/.task-tmp/step-repo.git"

if [ ! -d "$STEP_GIT" ] || [ -L "$STEP_GIT" ] || [ -L "$WT_ROOT/.task-tmp" ]; then
  echo "BBX_STEP_GIT_ERR: Missing step repository at $STEP_GIT" >&2
  exit 65
fi

locked_git() {
  python3 -B -c '
import fcntl, os, re, stat, subprocess, sys
path, git, git_dir, *args = sys.argv[1:]
try:
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    opened = os.fstat(fd)
    if not stat.S_ISREG(opened.st_mode):
        raise OSError("Lock must be a regular file")
    fcntl.flock(fd, fcntl.LOCK_EX)
    if not os.path.samestat(opened, os.lstat(path)):
        raise OSError("Lock path changed while waiting")
except OSError as exc:
    print(f"BBX_STEP_GIT_ERR: {exc}", file=sys.stderr)
    sys.exit(65)
command = [git, git_dir]
if args[:1] == ["export-bundle"]:
    _, output, base = args
    step = "refs/heads/step"
    args = ["bundle", "create", output, step]
    if base:
        if not re.fullmatch(r"[0-9a-f]{40}", base):
            print("BBX_STEP_GIT_ERR: Invalid bundle base SHA", file=sys.stderr)
            sys.exit(64)
        args.append(f"^{base}")
    else:
        # Retain the advertised HEAD in a legacy full bundle when HEAD names step.
        head = subprocess.run([*command, "symbolic-ref", "-q", "HEAD"], capture_output=True, text=True)
        if head.stdout.strip() == step:
            args.append("HEAD")
os.set_inheritable(fd, True)
os.execvp(git, [*command, *args])
' "$STEP_GIT/.bbx-step.lock" git --git-dir="$STEP_GIT" "$@"
}

SUB="${1:-}"
if [ "$SUB" = "export-bundle" ]; then
  OUT_BUNDLE="${2:-$WT_ROOT/.task-tmp/step-commits.bundle}"
  locked_git export-bundle "$OUT_BUNDLE" "${3:-}" >/dev/null
  printf '%s\n' "$OUT_BUNDLE"
  exit 0
fi

locked_git --work-tree="$WT_ROOT" "$@"
