#!/usr/bin/env bash
# Run the current test harness against a read-only plugin snapshot from Git.
set -euo pipefail

repo=$(cd -- "$(dirname -- "$0")/.." && pwd -P)
TEST_PATTERNS=(
  'test_v9*.py'
  'test_v71_pool_and_probes.py'
  'test_gateway_and_switcher.py'
  'test_v8*.py'
  'test_atlas_*.py'
)

usage() {
  printf 'Usage: %s [--target-sha <40-character commit SHA>]\n' "$0"
}

case $# in
  0) target=$(git -C "$repo" rev-parse --verify HEAD) ;;
  1)
    if [[ $1 == --help || $1 == -h ]]; then
      usage
      exit 0
    fi
    usage >&2
    exit 64
    ;;
  2)
    if [[ $1 != --target-sha || ! $2 =~ ^[0-9a-f]{40}$ ]]; then
      usage >&2
      exit 64
    fi
    target=$2
    ;;
  *) usage >&2; exit 64 ;;
esac

if [[ $(git -C "$repo" rev-parse --verify "$target^{commit}") != "$target" ]]; then
  printf 'Expected an existing candidate commit: %s\n' "$target" >&2
  exit 65
fi

if [[ -n ${TMPDIR:-} ]]; then
  scratch=$(mktemp -d "$TMPDIR/bbx-v9-selftest.XXXXXX")
else
  scratch=$(mktemp -d -t bbx-v9-selftest.XXXXXX)
fi
scratch=$(cd -- "$scratch" && pwd -P)
cleanup() {
  chmod -R u+w "$scratch"
  rm -rf -- "$scratch"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

fixture="$scratch/candidate"
releases="$scratch/releases"
snapshot="$releases/$target"
mkdir -p "$fixture/plugin" "$fixture/tests" "$releases" "$scratch/bin" "$scratch/plists" \
  "$scratch/home" "$scratch/config" "$scratch/tmp"

export HOME="$scratch/home" CODEX_HOME="$scratch/config/codex-home"
export CODEX_BLACKBOX_CONFIG_DIR="$scratch/config" CODEX_BLACKBOX_LOG_DIR="$scratch/logs"
export TMPDIR="$scratch/tmp" TMPDIR_HOST="$scratch/tmp" PYTHONDONTWRITEBYTECODE=1
export GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_COUNT=0 GIT_TERMINAL_PROMPT=0
unset BBX_RELEASE_LOCK_FD

printf 'Candidate snapshot %s\n' "$target"
git -C "$repo" archive "$target:plugin" | tar -xf - -C "$fixture/plugin"
git -C "$repo" archive "$target" scripts/publish-plugin-release.sh scripts/install-desktop-switcher.sh scripts/bbx_capture | tar -xf - -C "$fixture"
for pattern in "${TEST_PATTERNS[@]}"; do
  cp "$repo"/tests/$pattern "$fixture/tests/"
done
cp "$repo/tests/pool_transport_fixture.py" "$fixture/tests/"

assert_snapshot() {
  python3 -B -c '
import os
from pathlib import Path
from runpy import run_path
import stat
import sys

root = Path(sys.argv[1])
defaults = run_path(sys.argv[2])
rules = root / "rules"
expected = defaults["RELEASE_RULE_FILES"]
if (rules.is_symlink() or not rules.is_dir() or {entry.name for entry in rules.iterdir()} != set(expected)
        or any((rules / name).is_symlink() or not (rules / name).is_file() for name in expected)):
    names = ", ".join(sorted(expected))
    sys.exit(f"plugin/rules must contain only {names}")

executables = set(defaults["RELEASE_EXECUTABLE_FILES"])
for name in dict.fromkeys((*defaults["RELEASE_REQUIRED_FILES"], *executables)):
    path = root / name
    if path.is_symlink() or not path.is_file():
        sys.exit(f"Missing release file {name}")
    if name in executables and not path.stat().st_mode & 0o111:
        sys.exit(f"Release file is not executable: {name}")

def fail_walk(error):
    raise error

for directory, dirs, files in os.walk(root, onerror=fail_walk):
    for path in (Path(directory), *(Path(directory) / name for name in dirs + files)):
        mode = path.lstat().st_mode
        if mode & 0o222 or not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
            sys.exit(f"Expected a read-only release entry: {path}")
' "$1" "$repo/plugin/guards/defaults.py"
}

chmod -R a-w "$fixture/plugin"
assert_snapshot "$fixture/plugin"
cp -R "$fixture/plugin" "$snapshot"
chmod -R a-w "$snapshot"
assert_snapshot "$snapshot"

printf 'Publish and roll back using isolated release paths\n'
git -C "$fixture" init --quiet --template= --initial-branch=main
git -C "$fixture" add plugin
git -C "$fixture" -c user.name='BBX Selftest' -c user.email='selftest@example.test' \
  commit --quiet -m 'Candidate snapshot fixture'
fixture_sha=$(git -C "$fixture" rev-parse HEAD)
link="$scratch/active-plugin"
# Model an unloaded launchd domain while exercising the real publisher and pool stop.
printf '#!/bin/sh\nexit 1\n' > "$scratch/bin/launchctl"
chmod +x "$scratch/bin/launchctl"
publish=(/bin/sh "$fixture/scripts/publish-plugin-release.sh" "--plugin-link" "$link"
         "--releases-root" "$releases" "--plist-dir" "$scratch/plists")
PATH="$scratch/bin:$PATH" "${publish[@]}" "$fixture_sha"
[[ $(readlink "$link") == "$releases/$fixture_sha" ]]
assert_snapshot "$releases/$fixture_sha"
diff -rq "$snapshot" "$releases/$fixture_sha"
PATH="$scratch/bin:$PATH" "${publish[@]}" --rollback "$target"
[[ $(readlink "$link") == "$snapshot" ]]
assert_snapshot "$snapshot"

printf 'Run lifecycle, Seatbelt, V9 contract, pool, gateway and alert tests\n'
cd "$fixture"
status=0
if [[ $(uname -s) != Darwin || ! -x /usr/bin/sandbox-exec ]]; then
  printf 'The lifecycle verification requires macOS sandbox-exec.\n' >&2
  status=1
fi
for pattern in "${TEST_PATTERNS[@]}"; do
  python3 -B -m unittest discover -s tests -p "$pattern" || status=1
done
exit "$status"
