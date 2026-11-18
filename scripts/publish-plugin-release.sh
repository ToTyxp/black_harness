#!/usr/bin/env sh
# 母仓只读插件快照发布器 (P0-1):
# 1. 仅允许从母仓已提交的绿色主线基线 B0 (refs/heads/main) 导出 plugin/ 快照；
# 2. 快照落盘于 ~/.gemini-codex-runs/releases/<B0_sha>/ 并执行 chmod -R a-w 锁死只读；
# 3. 原子替换全局插件软链 ~/.gemini/config/plugins/codex-blackbox；
# 4. 初始化 ~/.config/codex-blackbox/triage.env (0600) 模板，可选一键启用 launchd 定时巡检。
#
# 用法:
#   ./scripts/publish-plugin-release.sh [--enable-timer] [--releases-root <dir>] [--plugin-link <path>] [B0_sha]

set -eu

REPO_ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
ENABLE_TIMER=0
RELEASES_ROOT="$HOME/.gemini-codex-runs/releases"
PLUGIN_LINK="$HOME/.gemini/config/plugins/codex-blackbox"
TARGET_B0=""

while [ "$#" -gt 0 ]; do
  case "$1" in
    --enable-timer)
      ENABLE_TIMER=1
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
    -h|--help)
      echo "Usage: $0 [--enable-timer] [--releases-root <dir>] [--plugin-link <path>] [B0_sha]"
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

if [ ! -d "$SNAP_DIR" ]; then
  STAGE_DIR="$RELEASES_REAL/.staging-${TARGET_B0}-$$"
  rm -rf "$STAGE_DIR"
  mkdir -p "$STAGE_DIR"
  git -C "$REPO_ROOT" archive "${TARGET_B0}:plugin" | tar -x -C "$STAGE_DIR"
  chmod +x "$STAGE_DIR"/scripts/*.py \
    "$STAGE_DIR"/skills/codex-dispatch/scripts/*.sh \
    "$STAGE_DIR"/skills/diff-dedup-review/scripts/*.sh \
    "$STAGE_DIR"/skills/diff-dedup-review/scripts/*.py 2>/dev/null || true
  mv "$STAGE_DIR" "$SNAP_DIR"
fi

# 强制锁死快照树只读 (chmod -R a-w)，防运行时或误操作原地篡改已批准门禁
chmod -R a-w "$SNAP_DIR"

[ -f "$SNAP_DIR/plugin.json" ] && [ -f "$SNAP_DIR/hooks.json" ] || {
  echo "PUBLISH_REJECT: 导出的快照缺失 plugin.json 或 hooks.json ($SNAP_DIR)" >&2
  exit 72
}

# POSIX 原子切换符号链接 (os.symlink + os.replace)
python3 - "$SNAP_DIR" "$PLUGIN_LINK" <<'PY'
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

# 确保私有 0600 凭证模板就绪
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

if [ "$ENABLE_TIMER" -eq 1 ]; then
  TIMER_OUT=$(python3 -B "$PLUGIN_LINK/scripts/triage_mailer.py" --install-timer)
  printf 'TIMER_STATUS=%s\n' "$(printf '%s' "$TIMER_OUT" | tr -d '\n')"
fi
