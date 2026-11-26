#!/usr/bin/env sh
# 发布母仓 main 的只读插件快照，或切回已有的只读快照。
# Usage: publish-plugin-release.sh [options] [B0_sha | --rollback <sha>]

set -eu

REPO_ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
ENABLE_TIMER=0
ENABLE_GATEWAY=0
RELEASES_ROOT="$HOME/.gemini-codex-runs/releases"
PLUGIN_LINK="$HOME/.gemini/config/plugins/codex-blackbox"
GW_LABEL=""
PLIST_DIR="$HOME/Library/LaunchAgents"
TARGET_B0=""
ROLLBACK_SHA=""

usage() {
  echo "Usage: $0 [--enable-gateway] [--enable-timer] [--releases-root <dir>] [--plugin-link <path>] [B0_sha | --rollback <sha>]"
}

parse_options() {
  while [ "$#" -gt 0 ]; do
    case "$1" in
      --enable-timer) ENABLE_TIMER=1; shift ;;
      --enable-gateway) ENABLE_GATEWAY=1; shift ;;
      -h|--help) usage; exit 0 ;;
      --releases-root|--plugin-link|--gateway-label|--plist-dir|--rollback)
        if [ "$#" -lt 2 ] || [ -z "$2" ]; then
          usage >&2
          exit 64
        fi
        case "$1" in
          --releases-root) RELEASES_ROOT="$2" ;;
          --plugin-link) PLUGIN_LINK="$2" ;;
          --gateway-label) GW_LABEL="$2" ;;
          --plist-dir) PLIST_DIR="$2" ;;
          --rollback)
            [ -z "$ROLLBACK_SHA" ] || { usage >&2; exit 64; }
            ROLLBACK_SHA="$2"
            ;;
        esac
        shift 2
        ;;
      -*)
        usage >&2
        exit 64
        ;;
      *)
        [ -z "$TARGET_B0" ] || { usage >&2; exit 64; }
        TARGET_B0="$1"
        shift
        ;;
    esac
  done
}
parse_options "$@"

if [ -n "$ROLLBACK_SHA" ]; then
  [ -z "$TARGET_B0" ] || { usage >&2; exit 64; }
  TARGET_B0="$ROLLBACK_SHA"
else
  if ! MAIN_SHA=$(git -C "$REPO_ROOT" rev-parse --verify refs/heads/main 2>/dev/null) ||
      [ "$(git -C "$REPO_ROOT" symbolic-ref --quiet HEAD)" != "refs/heads/main" ] ||
      [ "$(git -C "$REPO_ROOT" rev-parse --verify HEAD 2>/dev/null)" != "$MAIN_SHA" ]; then
    echo "PUBLISH_REJECT: 普通发布必须从母仓 refs/heads/main 的当前 checkout 执行" >&2
    exit 70
  fi
  TARGET_B0="${TARGET_B0:-$MAIN_SHA}"
fi

if ! printf '%s\n' "$TARGET_B0" | grep -Eq '^[0-9a-f]{40}$'; then
  echo "PUBLISH_REJECT: 快照名必须是 40 位固定 Commit SHA" >&2
  exit 64
fi

if [ -z "$ROLLBACK_SHA" ]; then
  if [ "$TARGET_B0" != "$MAIN_SHA" ]; then
    echo "PUBLISH_REJECT: SHA ($TARGET_B0) 必须等于母仓 refs/heads/main ($MAIN_SHA)" >&2
    exit 70
  fi
  DIRTY_PLUGIN=$(git -C "$REPO_ROOT" status --porcelain --untracked-files=all -- plugin)
  if [ -n "$DIRTY_PLUGIN" ]; then
    echo "PUBLISH_REJECT: 母仓 plugin/ 存在未提交改动" >&2
    printf '%s\n' "$DIRTY_PLUGIN" >&2
    exit 71
  fi
fi

RELEASES_REAL=$(python3 -B -c 'import os, sys; print(os.path.realpath(os.path.expanduser(sys.argv[1])))' "$RELEASES_ROOT")
PLUGIN_LINK=$(python3 -B -c 'import os, sys; print(os.path.abspath(os.path.expanduser(sys.argv[1])))' "$PLUGIN_LINK")
# Keep pool startup blocked across drain, link replacement, launchd and rollback.
if [ -z "${BBX_RELEASE_LOCK_FD:-}" ]; then
  exec python3 -B -c '
import fcntl, os, stat, sys
from pathlib import Path

link, script, *args = sys.argv[1:]
os.makedirs(os.path.dirname(link), exist_ok=True)
config = os.environ.get("CODEX_BLACKBOX_CONFIG_DIR", "").strip()
if not config:
    sys.path.insert(0, str(Path(script).resolve().parents[1] / "plugin"))
    from guards.policy import BBX_CONFIG_ROOT
    config = BBX_CONFIG_ROOT
config = os.path.realpath(os.path.expanduser(config))
os.makedirs(config, mode=0o700, exist_ok=True)
for path in (link + ".publish.lock", os.path.join(config, ".pool-launch.lock")):
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    metadata = os.fstat(fd)
    if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.getuid():
        sys.exit("PUBLISH_REJECT: 发布锁必须是当前用户的普通文件")
    fcntl.flock(fd, fcntl.LOCK_EX)
    os.set_inheritable(fd, True)
os.environ["BBX_RELEASE_LOCK_FD"] = str(fd)
os.execv("/bin/sh", ["sh", script, *args])
' "$PLUGIN_LINK" "$0" "$@"
fi
unset BBX_RELEASE_LOCK_FD

DEFAULTS_FILE="$REPO_ROOT/plugin/guards/defaults.py"
RELEASE_DEFAULTS=$(python3 -B -c '
from runpy import run_path
import sys

defaults = run_path(sys.argv[1])
print(defaults["GATEWAY_LAUNCHD_LABEL"], defaults["TRIAGE_TIMER_LAUNCHD_LABEL"], defaults["DEFAULT_RELEASE_DRAIN_SEC"])
' "$DEFAULTS_FILE")
# Parse the three space-separated values without shell temporary files.
DEFAULT_GW_LABEL=${RELEASE_DEFAULTS%% *}
RELEASE_DEFAULTS=${RELEASE_DEFAULTS#* }
TIMER_LABEL=${RELEASE_DEFAULTS% *}
DEFAULT_DRAIN_SEC=${RELEASE_DEFAULTS##* }
GW_LABEL="${GW_LABEL:-$DEFAULT_GW_LABEL}"
DRAIN_SEC="${BBX_RELEASE_DRAIN_SEC:-$DEFAULT_DRAIN_SEC}"

case "$DRAIN_SEC" in
  ""|*[!0-9]*)
    echo "PUBLISH_REJECT: BBX_RELEASE_DRAIN_SEC 必须是正整数" >&2
    exit 64
    ;;
esac
if ! [ "$DRAIN_SEC" -gt 0 ]; then
  echo "PUBLISH_REJECT: BBX_RELEASE_DRAIN_SEC 必须是正整数" >&2
  exit 64
fi

case "$GW_LABEL" in
  ""|.*|*..*|*[!A-Za-z0-9_.-]*|"$TIMER_LABEL")
    echo "PUBLISH_REJECT: 网关 launchd 标签无效" >&2
    exit 64
    ;;
esac

SNAP_DIR="$RELEASES_REAL/$TARGET_B0"
if [ -z "$ROLLBACK_SHA" ]; then
  mkdir -p "$RELEASES_REAL"
fi

verify_snapshot() {
  python3 -B -c '
import os
from pathlib import Path
from runpy import run_path
import stat
import sys

root = Path(sys.argv[1])
defaults = run_path(sys.argv[2])

def verify_rules(rules, expected):
    if (rules.is_symlink() or not rules.is_dir() or {entry.name for entry in rules.iterdir()} != set(expected)
            or any((rules / name).is_symlink() or not (rules / name).is_file() for name in expected)):
        names = ", ".join(sorted(expected))
        sys.exit(f"PUBLISH_REJECT: plugin/rules must contain only {names}")

verify_rules(root / "rules", defaults["RELEASE_RULE_FILES"])
executables = set(defaults["RELEASE_EXECUTABLE_FILES"])
for name in dict.fromkeys((*defaults["RELEASE_REQUIRED_FILES"], *executables)):
    path = root / name
    if path.is_symlink() or not path.is_file():
        sys.exit(f"PUBLISH_REJECT: 快照缺少普通文件 {name}")
    if name in executables and not path.stat().st_mode & 0o111:
        sys.exit(f"PUBLISH_REJECT: 快照文件必须可执行 {name}")

def fail_walk(error):
    raise error

for directory, dirs, files in os.walk(root, onerror=fail_walk):
    for path in (Path(directory), *(Path(directory) / name for name in dirs + files)):
        mode = path.lstat().st_mode
        if mode & 0o222 or not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
            sys.exit(f"PUBLISH_REJECT: 快照必须为只读目录树: {path}")
' "$1" "$DEFAULTS_FILE"
}

atomic_swap_symlink() {
  python3 -B -c '
import os, sys

target, link, expected = sys.argv[1:]
os.makedirs(os.path.dirname(link), exist_ok=True)
actual = os.readlink(link) if os.path.lexists(link) else ""
if actual != expected:
    sys.exit("PUBLISH_REJECT: 插件软链已被其他进程修改")
if target:
    tmp_link = f"{link}.tmp.{os.getpid()}"
    os.symlink(target, tmp_link)
    try:
        os.replace(tmp_link, link)
    finally:
        if os.path.lexists(tmp_link):
            os.unlink(tmp_link)
elif actual:
    os.unlink(link)
' "$1" "$PLUGIN_LINK" "$2"
}

LAUNCH_DOMAIN="gui/$(id -u)"
SWAP_STARTED=0
PUBLISH_DONE=0
GW_TOUCHED=0
TIMER_TOUCHED=0
STAGE_DIR=""
ROLLBACK_OK=1
ROLLBACK_TMP=$(
  umask 077
  if [ -n "${TMPDIR:-}" ]; then
    mktemp -d "$TMPDIR/pub-rollback.XXXXXX"
  else
    mktemp -d -t pub-rollback.XXXXXX
  fi
)

snapshot_agent() {
  agent="$1"
  if launchctl print "$LAUNCH_DOMAIN/$agent" >/dev/null 2>&1; then
    touch "$ROLLBACK_TMP/$agent.loaded"
    if [ ! -f "$PLIST_DIR/$agent.plist" ]; then
      echo "PUBLISH_REJECT: 缺少运行中的 $agent 的 plist，无法恢复服务" >&2
      return 1
    fi
  fi
  if [ -f "$PLIST_DIR/$agent.plist" ]; then
    cp -p "$PLIST_DIR/$agent.plist" "$ROLLBACK_TMP/$agent.plist"
  fi
}

refresh_gateway() {
  # Run the current installer against the selected serve script, including older snapshots.
  python3 -B -c '
from pathlib import Path
import sys

scripts, backup, target, label, plist_dir = sys.argv[1:]
sys.path.insert(0, scripts)
from codex_net_gateway import launchd_bind_arguments, main

sys.exit(main(["install-agent", "--script-path", target, "--label", label, "--plist-dir", plist_dir,
               *launchd_bind_arguments(Path(backup))]))
' "$REPO_ROOT/plugin/scripts" "$ROLLBACK_TMP/$GW_LABEL.plist" \
    "$PLUGIN_LINK/scripts/codex_net_gateway.py" "$GW_LABEL" "$PLIST_DIR"
}

restore_agent() {
  agent="$1"
  service="$LAUNCH_DOMAIN/$agent"
  launchctl bootout "$service" >/dev/null 2>&1 || true
  for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15; do
    if ! launchctl print "$service" >/dev/null 2>&1; then
      break
    fi
    sleep 0.1
  done
  if launchctl print "$service" >/dev/null 2>&1; then
    return 1
  fi
  if [ -f "$ROLLBACK_TMP/$agent.plist" ]; then
    cp -p "$ROLLBACK_TMP/$agent.plist" "$PLIST_DIR/$agent.plist" || return 1
  else
    rm -f "$PLIST_DIR/$agent.plist" || return 1
  fi
  if [ -f "$ROLLBACK_TMP/$agent.loaded" ]; then
    launchctl bootstrap "$LAUNCH_DOMAIN" "$PLIST_DIR/$agent.plist" >/dev/null 2>&1 &&
      launchctl print "$service" >/dev/null 2>&1
  fi
}

rollback_publish() {
  echo "PUBLISH_ROLLBACK: 正在恢复上一快照与 launchd 状态" >&2
  if [ "$(readlink "$PLUGIN_LINK" 2>/dev/null || true)" != "$PREV_LINK_TARGET" ] ||
      { [ -z "$PREV_LINK_TARGET" ] && [ -e "$PLUGIN_LINK" ]; }; then
    if ! atomic_swap_symlink "$PREV_LINK_TARGET" "$SNAP_DIR"; then
      ROLLBACK_OK=0
      echo "PUBLISH_ROLLBACK_FAILED: 插件软链恢复失败" >&2
    fi
  fi
  if [ "$GW_TOUCHED" -eq 1 ] && ! restore_agent "$GW_LABEL"; then
    ROLLBACK_OK=0
    echo "PUBLISH_ROLLBACK_FAILED: $GW_LABEL 恢复失败" >&2
  fi
  if [ "$TIMER_TOUCHED" -eq 1 ] && ! restore_agent "$TIMER_LABEL"; then
    ROLLBACK_OK=0
    echo "PUBLISH_ROLLBACK_FAILED: $TIMER_LABEL 恢复失败" >&2
  fi
}

finish_publish() {
  result="$?"
  trap - EXIT INT TERM
  if [ "$SWAP_STARTED" -eq 1 ] && [ "$PUBLISH_DONE" -eq 0 ]; then
    rollback_publish
  fi
  if [ -n "$STAGE_DIR" ]; then
    chmod -R u+w "$STAGE_DIR" 2>/dev/null || true
    rm -rf "$STAGE_DIR" || true
  fi
  if [ "$ROLLBACK_OK" -eq 1 ]; then
    rm -rf "$ROLLBACK_TMP" || true
  else
    printf 'PUBLISH_ROLLBACK_BACKUP=%s\n' "$ROLLBACK_TMP" >&2
  fi
  exit "$result"
}

trap finish_publish EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

if [ -L "$SNAP_DIR" ]; then
  echo "PUBLISH_REJECT: 快照目录必须是实际目录 ($SNAP_DIR)" >&2
  exit 72
fi
if [ ! -d "$SNAP_DIR" ]; then
  if [ -n "$ROLLBACK_SHA" ] || [ -e "$SNAP_DIR" ]; then
    echo "PUBLISH_REJECT: 找不到现有快照 ($SNAP_DIR)" >&2
    exit 72
  fi
  STAGE_DIR=$(mktemp -d "$RELEASES_REAL/.staging-$TARGET_B0.XXXXXX")
  git -C "$REPO_ROOT" archive --output="$ROLLBACK_TMP/plugin.tar" "$TARGET_B0:plugin"
  tar -xf "$ROLLBACK_TMP/plugin.tar" -C "$STAGE_DIR"
  chmod -R a-w "$STAGE_DIR"
  verify_snapshot "$STAGE_DIR" || exit 72
  for script in "$STAGE_DIR"/runtime/*.py "$STAGE_DIR"/runtime/*.sh "$STAGE_DIR"/runtime/hooks/* \
      "$STAGE_DIR"/scripts/*.py "$STAGE_DIR"/switcher/*.py; do
    if [ -f "$script" ] && [ ! -L "$script" ]; then
      chmod +x "$script"
    fi
  done
  python3 -B -c 'import os, sys; os.rename(*sys.argv[1:])' "$STAGE_DIR" "$SNAP_DIR"
  STAGE_DIR=""
fi
verify_snapshot "$SNAP_DIR" || exit 72

PREV_LINK_TARGET=""
DRAIN_SNAPSHOT="$SNAP_DIR"
if [ -L "$PLUGIN_LINK" ]; then
  PREV_LINK_TARGET=$(readlink "$PLUGIN_LINK")
  if [ -f "$PLUGIN_LINK/runtime/bbx_codex_pool.py" ]; then
    DRAIN_SNAPSHOT=$(python3 -B -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$PLUGIN_LINK")
  fi
elif [ -e "$PLUGIN_LINK" ]; then
  echo "PUBLISH_REJECT: 当前插件路径必须是软链 ($PLUGIN_LINK)" >&2
  exit 73
fi

snapshot_agent "$GW_LABEL" || exit 74
snapshot_agent "$TIMER_LABEL" || exit 77

if ! python3 -B "$DRAIN_SNAPSHOT/runtime/bbx_codex_pool.py" stop --wait "$DRAIN_SEC" >/dev/null; then
  echo "PUBLISH_REJECT: 旧池排空失败 ($DRAIN_SNAPSHOT)" >&2
  exit 75
fi

SWAP_STARTED=1
atomic_swap_symlink "$SNAP_DIR" "$PREV_LINK_TARGET" || exit 73
if [ "$(readlink "$PLUGIN_LINK")" != "$SNAP_DIR" ]; then
  echo "PUBLISH_REJECT: 插件软链未指向目标快照 ($SNAP_DIR)" >&2
  exit 73
fi

if [ -f "$ROLLBACK_TMP/$GW_LABEL.loaded" ]; then
  GW_TOUCHED=1
  refresh_gateway >&2 || exit 74
elif [ "$ENABLE_GATEWAY" -eq 1 ]; then
  GW_TOUCHED=1
  python3 -B "$PLUGIN_LINK/scripts/codex_net_gateway.py" install-agent \
    --script-path "$PLUGIN_LINK/scripts/codex_net_gateway.py" \
    --label "$GW_LABEL" --plist-dir "$PLIST_DIR" >&2 || exit 74
fi

ENV_FILE=$(python3 -B -c '
from pathlib import Path
import sys

sys.path.insert(0, str(Path(sys.argv[1]) / "scripts"))
import triage_mailer

print(triage_mailer.ensure_triage_env_template(triage_mailer.get_config_dir()))
' "$PLUGIN_LINK") || exit 76

if [ -f "$ROLLBACK_TMP/$TIMER_LABEL.loaded" ]; then
  TIMER_TOUCHED=1
  # A rollback target may predate the refresh command.
  TIMER_OUT=$(python3 -B "$REPO_ROOT/plugin/scripts/triage_mailer.py" --refresh-timer \
    --label "$TIMER_LABEL" --plist-dir "$PLIST_DIR" --script-entry "$PLUGIN_LINK/scripts/triage_mailer.py") || exit 77
elif [ "$ENABLE_TIMER" -eq 1 ]; then
  TIMER_TOUCHED=1
  TIMER_OUT=$(python3 -B "$PLUGIN_LINK/scripts/triage_mailer.py" --install-timer \
    --label "$TIMER_LABEL" --plist-dir "$PLIST_DIR") || exit 77
fi

PUBLISH_DONE=1
echo "PUBLISHED_SNAPSHOT=$SNAP_DIR"
echo "ACTIVE_PLUGIN_SYMLINK=$PLUGIN_LINK -> $SNAP_DIR"
echo "TRIAGE_ENV_TEMPLATE=$ENV_FILE"
if [ "$GW_TOUCHED" -eq 1 ]; then
  echo "GATEWAY_AGENT_STATUS=ACTIVE ($GW_LABEL)"
fi
if [ "$TIMER_TOUCHED" -eq 1 ]; then
  printf 'TIMER_STATUS=%s\n' "$(printf '%s' "$TIMER_OUT" | tr -d '\n')"
fi
