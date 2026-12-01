#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd -P)"
RELEASES_DIR="${BBX_RELEASES_DIR:-$HOME/.gemini-codex-runs/releases}"
PLUGINS_DIR="${BBX_PLUGINS_DIR:-$HOME/.gemini/config/plugins}"
SIDECARS_DIR="${BBX_SIDECARS_DIR:-$HOME/.gemini/config/sidecars}"
CONFIG_DIR="${CODEX_BLACKBOX_CONFIG_DIR:-$HOME/.config/bbx-runtime}"
LAUNCHAGENTS_DIR="${BBX_LAUNCHAGENTS_DIR:-$HOME/Library/LaunchAgents}"
SKIP_LAUNCHCTL=0
MODE="publish"
TARGET_SHA=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --target-sha) TARGET_SHA="$2"; shift 2 ;;
    --releases-dir) RELEASES_DIR="$2"; shift 2 ;;
    --plugins-dir) PLUGINS_DIR="$2"; shift 2 ;;
    --sidecars-dir) SIDECARS_DIR="$2"; shift 2 ;;
    --config-dir) CONFIG_DIR="$2"; shift 2 ;;
    --launchagents-dir) LAUNCHAGENTS_DIR="$2"; shift 2 ;;
    --skip-launchctl) SKIP_LAUNCHCTL=1; shift ;;
    --rollback) MODE="rollback_v10"; TARGET_SHA="$2"; shift 2 ;;
    --rollback-v9) MODE="rollback_v9"; shift ;;
    *) echo "Unknown argument: $1" >&2; exit 2 ;;
  esac
done

mkdir -p "$RELEASES_DIR" "$PLUGINS_DIR" "$CONFIG_DIR" "$LAUNCHAGENTS_DIR"

atomic_symlink() {
  local target="$1"
  local link_path="$2"
  local tmp_link="${link_path}.tmp.$$"
  rm -f "$tmp_link"
  ln -s "$target" "$tmp_link"
  python3 -B -c 'import os, sys; os.replace(sys.argv[1], sys.argv[2])' "$tmp_link" "$link_path"
}

rebind_launchagent() {
  local alerter_target="$1"
  local plist_path="$LAUNCHAGENTS_DIR/com.gemini-codex.triage-mailer.plist"
  PYTHONPATH="$REPO_ROOT" python3 -B - "$alerter_target" "$plist_path" <<'PY_PLIST'
from pathlib import Path
import sys
from boxes.triage_alerter import render_launchd_plist

alerter_path = Path(sys.argv[1])
plist_out = Path(sys.argv[2])
plist_out.parent.mkdir(parents=True, exist_ok=True)
plist_out.write_bytes(render_launchd_plist(alerter_path))
PY_PLIST
  if [[ "$SKIP_LAUNCHCTL" -eq 0 ]] && command -v launchctl >/dev/null 2>&1; then
    launchctl bootout "gui/$(id -u)" "$plist_path" >/dev/null 2>&1 || true
    launchctl bootstrap "gui/$(id -u)" "$plist_path" >/dev/null 2>&1 || true
  fi
}

if [[ "$MODE" == "rollback_v9" ]]; then
  PRE_V10_FILE="$RELEASES_DIR/.pre-v10-target"
  if [[ ! -f "$PRE_V10_FILE" ]]; then
    echo "Missing V9 rollback record: $PRE_V10_FILE" >&2
    exit 1
  fi
  V9_TARGET="$(cat "$PRE_V10_FILE")"
  if [[ ! -d "$V9_TARGET" ]]; then
    echo "Recorded V9 snapshot directory does not exist: $V9_TARGET" >&2
    exit 1
  fi
  PYTHONPATH="$REPO_ROOT" CODEX_BLACKBOX_CONFIG_DIR="$CONFIG_DIR" python3 -B -c 'from boxes.codex_runner import CodexRunner; CodexRunner().drain_pool(15.0)' || true
  rm -f "$PLUGINS_DIR/bbx-runtime" "$PLUGINS_DIR/bbx-conductor" "$PLUGINS_DIR/bbx-observer"
  atomic_symlink "$V9_TARGET" "$PLUGINS_DIR/codex-blackbox"
  if [[ -f "$RELEASES_DIR/.pre-v10-plist.bak" ]]; then
    cp "$RELEASES_DIR/.pre-v10-plist.bak" "$LAUNCHAGENTS_DIR/com.gemini-codex.triage-mailer.plist"
    if [[ "$SKIP_LAUNCHCTL" -eq 0 ]] && command -v launchctl >/dev/null 2>&1; then
      launchctl bootout "gui/$(id -u)" "$LAUNCHAGENTS_DIR/com.gemini-codex.triage-mailer.plist" >/dev/null 2>&1 || true
      launchctl bootstrap "gui/$(id -u)" "$LAUNCHAGENTS_DIR/com.gemini-codex.triage-mailer.plist" >/dev/null 2>&1 || true
    fi
  fi
  if [[ -d "$SIDECARS_DIR/.retired-bbx-retry-attribution" && ! -e "$SIDECARS_DIR/bbx-retry-attribution" ]]; then
    mv "$SIDECARS_DIR/.retired-bbx-retry-attribution" "$SIDECARS_DIR/bbx-retry-attribution"
  fi
  echo "{\"ok\":true,\"mode\":\"rollback-v9\",\"restored\":\"$V9_TARGET\"}"
  exit 0
fi

if [[ "$MODE" == "publish" ]]; then
  if [[ -z "$TARGET_SHA" ]]; then
    BRANCH="$(git -C "$REPO_ROOT" symbolic-ref -q --short HEAD || true)"
    if [[ "$BRANCH" != "main" ]]; then
      echo "Refusing unpinned publish outside main branch (current: ${BRANCH:-detached}); pass --target-sha for snapshot rehearsal" >&2
      exit 1
    fi
    if [[ -n "$(git -C "$REPO_ROOT" status --porcelain)" ]]; then
      echo "Refusing publish from dirty working tree" >&2
      exit 1
    fi
    TARGET_SHA="$(git -C "$REPO_ROOT" rev-parse --verify HEAD)"
  fi
  PYTHONPATH="$REPO_ROOT" python3 -B "$REPO_ROOT/assembly/build_release.py" \
    --repo "$REPO_ROOT" --releases-dir "$RELEASES_DIR" --target-sha "$TARGET_SHA" >/dev/null
else
  PYTHONPATH="$REPO_ROOT" python3 -B "$REPO_ROOT/assembly/build_release.py" \
    --repo "$REPO_ROOT" --releases-dir "$RELEASES_DIR" --target-sha "$TARGET_SHA" --verify-only >/dev/null
fi

SNAP_DIR="$RELEASES_DIR/$TARGET_SHA"
CURRENT_LINK="$RELEASES_DIR/current"

if [[ -L "$PLUGINS_DIR/codex-blackbox" && ! -f "$RELEASES_DIR/.pre-v10-target" ]]; then
  python3 -B -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$PLUGINS_DIR/codex-blackbox" > "$RELEASES_DIR/.pre-v10-target"
  if [[ -f "$LAUNCHAGENTS_DIR/com.gemini-codex.triage-mailer.plist" ]]; then
    cp "$LAUNCHAGENTS_DIR/com.gemini-codex.triage-mailer.plist" "$RELEASES_DIR/.pre-v10-plist.bak"
  fi
fi

# Drain active pool under launch lock, swap releases/current atomically, and RELEASE lock BEFORE smoke checks.
PYTHONPATH="$REPO_ROOT" python3 -B - "$CONFIG_DIR" "$SNAP_DIR" "$CURRENT_LINK" "$PLUGINS_DIR" "$SIDECARS_DIR" <<'PY_SWAP'
import fcntl
import os
from pathlib import Path
import sys

from boxes.codex_runner import CodexRunner

cfg_dir, snap_dir, current_link, plugins_dir, sidecars_dir = [Path(p) for p in sys.argv[1:6]]
cfg_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
CodexRunner(config_dir=cfg_dir).drain_pool(15.0)

lock_path = cfg_dir / ".pool-launch.lock"
fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
try:
    fcntl.flock(fd, fcntl.LOCK_EX)
    tmp_current = current_link.parent / f".current.tmp.{os.getpid()}"
    tmp_current.unlink(missing_ok=True)
    os.symlink(str(snap_dir), tmp_current)
    os.replace(tmp_current, current_link)

    for bundle in ("bbx-runtime", "bbx-conductor", "bbx-observer"):
        link = plugins_dir / bundle
        target = current_link / bundle
        tmp = plugins_dir / f".{bundle}.tmp.{os.getpid()}"
        tmp.unlink(missing_ok=True)
        os.symlink(str(target), tmp)
        os.replace(tmp, link)

    old_v9 = plugins_dir / "codex-blackbox"
    if old_v9.is_symlink():
        old_v9.unlink()

    legacy_sidecar = sidecars_dir / "bbx-retry-attribution"
    retired_sidecar = sidecars_dir / ".retired-bbx-retry-attribution"
    if legacy_sidecar.exists() and not retired_sidecar.exists():
        legacy_sidecar.rename(retired_sidecar)
finally:
    fcntl.flock(fd, fcntl.LOCK_UN)
    os.close(fd)
PY_SWAP

rebind_launchagent "$CURRENT_LINK/triage-alerter/alerter.py"

SMOKE_LOG_DIR="$(mktemp -d "${TMPDIR:-/tmp}/bbx-smoke-logs.XXXXXX")"
trap 'rm -rf "$SMOKE_LOG_DIR"' EXIT
BBX_LOG_DIR="$SMOKE_LOG_DIR" CODEX_BLACKBOX_CONFIG_DIR="$CONFIG_DIR" \
  python3 -B "$PLUGINS_DIR/bbx-runtime/bin/bbx" status --pool >/dev/null
printf '{}' | BBX_LOG_DIR="$SMOKE_LOG_DIR" CODEX_BLACKBOX_CONFIG_DIR="$CONFIG_DIR" \
  python3 -B "$PLUGINS_DIR/bbx-runtime/runtime/runtime_hook.py" --event Stop >/dev/null

echo "{\"ok\":true,\"mode\":\"$MODE\",\"target_sha\":\"$TARGET_SHA\",\"current\":\"$CURRENT_LINK\"}"
