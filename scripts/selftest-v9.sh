#!/usr/bin/env bash
# Run the current test harness against a read-only plugin snapshot from Git.
set -euo pipefail

repo=$(cd -- "$(dirname -- "$0")/.." && pwd -P)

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

scratch=$(mktemp -d "${TMPDIR:-/tmp}/bbx-v9-selftest.XXXXXX")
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
git -C "$repo" archive "$target" scripts/publish-plugin-release.sh scripts/bbx_capture/fake_codex.py \
  scripts/bbx_capture/codex_args.py scripts/bbx_capture/fake_scenario.py | tar -xf - -C "$fixture"
cp "$repo"/tests/test_v9*.py "$repo"/tests/test_v71_pool_and_probes.py "$repo"/tests/test_v8*.py \
  "$repo"/tests/test_gateway_and_switcher.py "$repo"/tests/pool_transport_fixture.py "$fixture/tests/"

assert_snapshot() {
  python3 -B -c '
from pathlib import Path
import sys

root = Path(sys.argv[1])
required = ("plugin.json", "hooks.json", "runtime/bbx.py", "runtime/bbx_git.py",
            "runtime/bbx_ledger.py", "runtime/bbx_adapters.py", "runtime/hooks/commit-msg")
for name in required:
    path = root / name
    if not path.is_file() or path.is_symlink():
        sys.exit(f"Missing release file {name}")
for path in (root, *root.rglob("*")):
    if path.is_symlink() or path.stat().st_mode & 0o222:
        sys.exit(f"Expected a read-only release entry: {path}")
if not (root / required[-1]).stat().st_mode & 0o111:
    sys.exit("commit-msg is not executable")
' "$1"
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
for pattern in 'test_v9*.py' 'test_v71_pool_and_probes.py' 'test_gateway_and_switcher.py' 'test_v8*.py'; do
  python3 -B -m unittest discover -s tests -p "$pattern" || status=1
done
exit "$status"
