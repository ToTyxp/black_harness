#!/usr/bin/env sh
# 母仓只读插件快照发布器 (V8.0):
# 1. 仅允许从母仓已提交的绿色主线基线 B0 (refs/heads/main) 导出 plugin/ 快照；
# 2. 快照落盘于 ~/.gemini-codex-runs/releases/<B0_sha>/ 并执行 chmod -R a-w 锁死只读；
# 3. 原子替换全局插件软链 ~/.gemini/config/plugins/codex-blackbox，并校验软链实指；
# 4. 唯一拥有本机新/澳智能网关 launchd 服务的版本交接权（失败自动回滚软链与旧 plist）；
# 5. 初始化 ~/.config/codex-blackbox/triage.env (0600) 模板，可选启用 launchd 定时巡检。
#
# 用法:
#   ./scripts/publish-plugin-release.sh [--enable-gateway] [--enable-timer] [--releases-root <dir>] [--plugin-link <path>] [B0_sha]

set -eu

REPO_ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
ENABLE_TIMER=0
ENABLE_GATEWAY=0
RELEASES_ROOT="$HOME/.gemini-codex-runs/releases"
PLUGIN_LINK="$HOME/.gemini/config/plugins/codex-blackbox"
GW_LABEL="com.codex-blackbox.net-gateway"
PLIST_DIR="$HOME/Library/LaunchAgents"
TARGET_B0=""

while [ "$#" -gt 0 ]; do
  case "$1" in
    --enable-timer)
      ENABLE_TIMER=1
      shift
      ;;
    --enable-gateway)
      ENABLE_GATEWAY=1
      shift
      ;;
    --releases-root)
      RELEASES_ROOT="${2:-}"
      shift 2
      ;;
    --plugin-link)
      PLUGIN_LINK="${2:-}"
      shift 2
      ;;
    --gateway-label)
      GW_LABEL="${2:-}"
      shift 2
      ;;
    --plist-dir)
      PLIST_DIR="${2:-}"
      shift 2
      ;;
    -h|--help)
      echo "Usage: $0 [--enable-gateway] [--enable-timer] [--releases-root <dir>] [--plugin-link <path>] [B0_sha]"
      exit 0
      ;;
    *)
      TARGET_B0="$1"
      shift
      ;;
  esac
done

MAIN_SHA=$(git -C "$REPO_ROOT" rev-parse --verify refs/heads/main)
if [ -z "$TARGET_B0" ]; then
  TARGET_B0="$MAIN_SHA"
fi

printf '%s' "$TARGET_B0" | grep -Eq '^[0-9a-f]{40}$' || {
  echo "PUBLISH_REJECT: B0_sha 必须是 40 位固定 Commit SHA，收到 '$TARGET_B0'" >&2
  exit 64
}

if [ "$TARGET_B0" != "$MAIN_SHA" ]; then
  echo "PUBLISH_REJECT: 传入 SHA ($TARGET_B0) 不等于母仓当前批准主线 refs/heads/main ($MAIN_SHA)！" >&2
  exit 70
fi

DIRTY_PLUGIN=$(git -C "$REPO_ROOT" status --porcelain --untracked-files=all -- plugin)
if [ -n "$DIRTY_PLUGIN" ]; then
  echo "PUBLISH_REJECT: 母仓 plugin/ 存在未提交改动，严禁绕过 B0 基线直接发布：" >&2
  printf '%s\n' "$DIRTY_PLUGIN" >&2
  exit 71
fi

RELEASES_REAL=$(python3 -c 'import os, sys; print(os.path.realpath(os.path.expanduser(sys.argv[1])))' "$RELEASES_ROOT")
mkdir -p "$RELEASES_REAL"
SNAP_DIR="$RELEASES_REAL/$TARGET_B0"

verify_rules() {
  python3 -B - "$1/rules" <<'PY_RULES'
from pathlib import Path
import sys

rules = Path(sys.argv[1])
expected = {"GEMINI.md", "WORKFLOWS.md", "REPO_HYGIENE.md"}
if (rules.is_symlink() or not rules.is_dir() or {entry.name for entry in rules.iterdir()} != expected
        or any((rules / name).is_symlink() or not (rules / name).is_file() for name in expected)):
    sys.exit(f"PUBLISH_REJECT: plugin/rules must contain only {', '.join(sorted(expected))}")
PY_RULES
}

if [ ! -d "$SNAP_DIR" ]; then
  STAGE_DIR="$RELEASES_REAL/.staging-${TARGET_B0}-$$"
  rm -rf "$STAGE_DIR"
  mkdir -p "$STAGE_DIR"
  git -C "$REPO_ROOT" archive "${TARGET_B0}:plugin" | tar -x -C "$STAGE_DIR"
  if ! verify_rules "$STAGE_DIR"; then
    rm -rf "$STAGE_DIR"
    exit 72
  fi
  chmod +x "$STAGE_DIR"/runtime/*.py
  chmod +x "$STAGE_DIR"/scripts/*.py \
    "$STAGE_DIR"/switcher/*.py \
    "$STAGE_DIR"/runtime/*.sh 2>/dev/null || true
  if [ -d "$STAGE_DIR/runtime/hooks" ]; then
    chmod +x "$STAGE_DIR"/runtime/hooks/*
  fi
  mv "$STAGE_DIR" "$SNAP_DIR"
fi

verify_rules "$SNAP_DIR" || exit 72
chmod -R a-w "$SNAP_DIR"

[ -f "$SNAP_DIR/plugin.json" ] && [ -f "$SNAP_DIR/hooks.json" ] || {
  echo "PUBLISH_REJECT: 导出的快照缺失 plugin.json 或 hooks.json ($SNAP_DIR)" >&2
  exit 72
}

# 记录切换前状态以便交接失败时完整回滚
PREV_LINK_TARGET=""
if [ -L "$PLUGIN_LINK" ]; then
  PREV_LINK_TARGET=$(readlink "$PLUGIN_LINK" || true)
fi

GW_PLIST_PATH="$PLIST_DIR/${GW_LABEL}.plist"
WAS_GW_LOADED=0
if launchctl print "gui/$(id -u)/$GW_LABEL" >/dev/null 2>&1; then
  WAS_GW_LOADED=1
fi
ROLLBACK_TMP=$(mktemp -d "${TMPDIR:-/tmp}/pub-rollback.XXXXXX")
cleanup_pub() {
  rm -rf "$ROLLBACK_TMP"
}
trap cleanup_pub EXIT INT TERM

HAD_GW_PLIST=0
if [ -f "$GW_PLIST_PATH" ]; then
  HAD_GW_PLIST=1
  cp "$GW_PLIST_PATH" "$ROLLBACK_TMP/prev_gw.plist"
fi

atomic_swap_symlink() {
  python3 - "$1" "$2" <<'PY'
import os, sys

snap_dir = sys.argv[1]
plugin_link = os.path.abspath(os.path.expanduser(sys.argv[2]))
os.makedirs(os.path.dirname(plugin_link), exist_ok=True)
tmp_link = f"{plugin_link}.tmp.{os.getpid()}"
try:
    if os.path.lexists(tmp_link):
        os.unlink(tmp_link)
    os.symlink(snap_dir, tmp_link)
    os.replace(tmp_link, plugin_link)
finally:
    if os.path.lexists(tmp_link):
        os.unlink(tmp_link)
PY
}

atomic_swap_symlink "$SNAP_DIR" "$PLUGIN_LINK"

ACTUAL_LINK_TARGET=$(readlink "$PLUGIN_LINK")
if [ "$ACTUAL_LINK_TARGET" != "$SNAP_DIR" ]; then
  echo "PUBLISH_REJECT: 软链切换后实指 ($ACTUAL_LINK_TARGET) 不等于目标快照 ($SNAP_DIR)！" >&2
  exit 73
fi

# Stop admitting turns to the old release and let its active turns finish.
python3 -B "$PLUGIN_LINK/runtime/bbx_codex_pool.py" stop >/dev/null

# 串行交接网关服务（若指定 --enable-gateway 或原先已安装运行）
if [ "$ENABLE_GATEWAY" -eq 1 ] || [ "$WAS_GW_LOADED" -eq 1 ]; then
  set +e
  GW_INSTALL_OUT=$(python3 -B "$PLUGIN_LINK/scripts/codex_net_gateway.py" install-agent \
    --script-path "$PLUGIN_LINK/scripts/codex_net_gateway.py" \
    --label "$GW_LABEL" \
    --plist-dir "$PLIST_DIR" 2>&1)
  GW_RC=$?
  set -e
  if [ "$GW_RC" -ne 0 ]; then
    echo "PUBLISH_ROLLBACK: 新网关实例启动核验失败，正在回滚插件软链与 launchd 状态..." >&2
    if [ -n "$PREV_LINK_TARGET" ]; then
      atomic_swap_symlink "$PREV_LINK_TARGET" "$PLUGIN_LINK"
    else
      rm -f "$PLUGIN_LINK"
    fi
    if [ "$HAD_GW_PLIST" -eq 1 ] && [ "$WAS_GW_LOADED" -eq 1 ]; then
      cp "$ROLLBACK_TMP/prev_gw.plist" "$GW_PLIST_PATH"
      launchctl bootout "gui/$(id -u)/$GW_LABEL" >/dev/null 2>&1 || true
      for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15; do
        launchctl print "gui/$(id -u)/$GW_LABEL" >/dev/null 2>&1 || break
        sleep 0.1
      done
      launchctl bootstrap "gui/$(id -u)" "$GW_PLIST_PATH" >/dev/null 2>&1 || true
    else
      launchctl bootout "gui/$(id -u)/$GW_LABEL" >/dev/null 2>&1 || true
      [ "$HAD_GW_PLIST" -eq 0 ] && rm -f "$GW_PLIST_PATH"
    fi
    printf '%s\n' "$GW_INSTALL_OUT" >&2
    exit 74
  fi
fi

ENV_FILE=$(python3 -B - "$PLUGIN_LINK" <<'PY'
import os, sys
p_link = os.path.abspath(os.path.expanduser(sys.argv[1]))
sys.path.insert(0, os.path.join(p_link, "scripts"))
import triage_mailer
print(triage_mailer.ensure_triage_env_template(triage_mailer.get_config_dir()))
PY
)

echo "PUBLISHED_SNAPSHOT=$SNAP_DIR"
echo "ACTIVE_PLUGIN_SYMLINK=$PLUGIN_LINK -> $(readlink "$PLUGIN_LINK")"
echo "TRIAGE_ENV_TEMPLATE=$ENV_FILE"
if [ "$ENABLE_GATEWAY" -eq 1 ] || [ "$WAS_GW_LOADED" -eq 1 ]; then
  echo "GATEWAY_AGENT_STATUS=ACTIVE ($GW_LABEL)"
fi

if [ "$ENABLE_TIMER" -eq 1 ]; then
  TIMER_OUT=$(python3 -B "$PLUGIN_LINK/scripts/triage_mailer.py" --install-timer)
  printf 'TIMER_STATUS=%s\n' "$(printf '%s' "$TIMER_OUT" | tr -d '\n')"
fi
