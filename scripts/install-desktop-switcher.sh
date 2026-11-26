#!/usr/bin/env sh
# 从已验证固定提交 SHA 导出母仓同源桌面切换器源码，暂存编译、Ad-hoc 重签、严格验签后原子安装至桌面。
# 用法:
#   ./scripts/install-desktop-switcher.sh [--target-app <path>] [--backup-dir <dir>] [--build-only <out_app>] <40-char-SHA>

set -eu

TARGET_APP=""
BACKUP_DIR=""
BUILD_ONLY_OUT=""
COMMIT_SHA=""
SHOW_HELP=""

reject_args() {
  printf 'SWITCHER_INSTALL_REJECT: %s\n' "$1" >&2
  exit 64
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --target-app|--backup-dir|--build-only)
      case "${2:-}" in
        ''|-*) reject_args "选项 $1 需要非空路径参数" ;;
      esac
      case "$1" in
        --target-app) TARGET_APP="$2" ;;
        --backup-dir) BACKUP_DIR="$2" ;;
        --build-only) BUILD_ONLY_OUT="$2" ;;
      esac
      shift 2
      ;;
    -h|--help)
      SHOW_HELP=1
      shift
      ;;
    -*)
      reject_args "未知选项 '$1'"
      ;;
    *)
      [ -z "$COMMIT_SHA" ] || reject_args "多余的位置参数 '$1'"
      [ -n "$1" ] || reject_args "Commit SHA 不能为空"
      COMMIT_SHA="$1"
      shift
      ;;
  esac
done

if [ -n "$SHOW_HELP" ]; then
  echo "Usage: $0 [--target-app <path>] [--backup-dir <dir>] [--build-only <out_app>] <40-char-SHA>"
  exit 0
fi

printf '%s' "$COMMIT_SHA" | grep -Eq '^[0-9a-f]{40}$' ||
  reject_args "必须显式传入 40 位固定 Commit SHA，收到 '$COMMIT_SHA'"

REPO_ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
TARGET_APP=${TARGET_APP:-"$HOME/Desktop/Codex Proxy Switcher.app"}
BACKUP_DIR=${BACKUP_DIR:-"$HOME/.codex/proxy-switcher-backups"}

git -C "$REPO_ROOT" cat-file -e "${COMMIT_SHA}:plugin/switcher/proxy_switcher.py" || {
  echo "SWITCHER_INSTALL_REJECT: 提交 ($COMMIT_SHA) 中不存在 plugin/switcher/proxy_switcher.py" >&2
  exit 65
}
git -C "$REPO_ROOT" cat-file -e "${COMMIT_SHA}:plugin/switcher/main.applescript" || {
  echo "SWITCHER_INSTALL_REJECT: 提交 ($COMMIT_SHA) 中不存在 plugin/switcher/main.applescript" >&2
  exit 65
}

WORK_TMP=$(mktemp -d "${TMPDIR:-/tmp}/switcher-build.XXXXXX")
cleanup() {
  rm -rf "$WORK_TMP"
}
trap cleanup EXIT INT TERM

SRC_EXPORT="$WORK_TMP/src"
mkdir -p "$SRC_EXPORT"
git -C "$REPO_ROOT" archive "${COMMIT_SHA}:plugin/switcher" | tar -x -C "$SRC_EXPORT"

STAGE_APP="$WORK_TMP/Codex Proxy Switcher.app"

if [ -d "$TARGET_APP" ]; then
  /usr/bin/ditto "$TARGET_APP" "$STAGE_APP"
  rm -rf "$STAGE_APP/Contents/_CodeSignature"
  /usr/bin/osacompile -o "$STAGE_APP/Contents/Resources/Scripts/main.scpt" "$SRC_EXPORT/main.applescript"
else
  /usr/bin/osacompile -o "$STAGE_APP" "$SRC_EXPORT/main.applescript"
  /usr/bin/plutil -replace CFBundleIdentifier -string "local.yxp.codex-proxy-switcher" "$STAGE_APP/Contents/Info.plist"
fi

cp "$SRC_EXPORT/proxy_switcher.py" "$STAGE_APP/Contents/Resources/proxy_switcher.py"
chmod 755 "$STAGE_APP/Contents/Resources/proxy_switcher.py"

/usr/bin/codesign --force --deep --sign - --identifier "local.yxp.codex-proxy-switcher" "$STAGE_APP"
/usr/bin/codesign --verify --deep --strict --verbose=2 "$STAGE_APP" >/dev/null 2>&1
/usr/bin/osadecompile "$STAGE_APP/Contents/Resources/Scripts/main.scpt" >/dev/null

# Verify byte-for-byte SHA-256 identity between <COMMIT_SHA>:plugin/switcher/proxy_switcher.py and sealed bundle resource
EXPECTED_PY_SHA=$(shasum -a 256 "$SRC_EXPORT/proxy_switcher.py" | awk '{print $1}')
ACTUAL_PY_SHA=$(shasum -a 256 "$STAGE_APP/Contents/Resources/proxy_switcher.py" | awk '{print $1}')
if [ "$EXPECTED_PY_SHA" != "$ACTUAL_PY_SHA" ]; then
  echo "SWITCHER_INSTALL_REJECT: 包内 proxy_switcher.py 摘要 ($ACTUAL_PY_SHA) 与提交 ($EXPECTED_PY_SHA) 不一致！" >&2
  exit 66
fi

/usr/bin/python3 "$STAGE_APP/Contents/Resources/proxy_switcher.py" --help >/dev/null

if [ -n "$BUILD_ONLY_OUT" ]; then
  rm -rf "$BUILD_ONLY_OUT"
  /usr/bin/ditto "$STAGE_APP" "$BUILD_ONLY_OUT"
  /usr/bin/codesign --verify --deep --strict "$BUILD_ONLY_OUT"
  echo "BUILT_SWITCHER_APP=$BUILD_ONLY_OUT"
  echo "VERIFIED_SOURCE_SHA=$COMMIT_SHA"
  echo "PROXY_SWITCHER_PY_SHA256=$ACTUAL_PY_SHA"
  exit 0
fi

mkdir -p "$BACKUP_DIR"
chmod 700 "$BACKUP_DIR"
BACKUP_PATH=""
if [ -d "$TARGET_APP" ]; then
  TS=$(date +%Y%m%d-%H%M%S)
  BACKUP_PATH="$BACKUP_DIR/Codex Proxy Switcher.app.bak-$TS"
  /usr/bin/ditto "$TARGET_APP" "$BACKUP_PATH"
  /usr/bin/codesign --verify --deep --strict "$BACKUP_PATH"
fi

DEST_DIR=$(dirname "$TARGET_APP")
STAGE_IN_DEST="$DEST_DIR/.Codex Proxy Switcher.staging.$$.app"
rm -rf "$STAGE_IN_DEST"
/usr/bin/ditto "$STAGE_APP" "$STAGE_IN_DEST"
/usr/bin/codesign --verify --deep --strict "$STAGE_IN_DEST"

python3 - "$STAGE_IN_DEST" "$TARGET_APP" <<'PY'
import os, shutil, sys

stage_app, target_app = sys.argv[1], sys.argv[2]
old_trash = f"{target_app}.replacing.{os.getpid()}"
if os.path.exists(old_trash):
    shutil.rmtree(old_trash)
if os.path.exists(target_app):
    os.rename(target_app, old_trash)
try:
    os.rename(stage_app, target_app)
except Exception:
    if os.path.exists(old_trash) and not os.path.exists(target_app):
        os.rename(old_trash, target_app)
    raise
finally:
    if os.path.exists(old_trash):
        shutil.rmtree(old_trash)
PY

/usr/bin/codesign --verify --deep --strict "$TARGET_APP"

echo "INSTALLED_SWITCHER_APP=$TARGET_APP"
echo "VERIFIED_SOURCE_SHA=$COMMIT_SHA"
echo "PROXY_SWITCHER_PY_SHA256=$ACTUAL_PY_SHA"
if [ -n "$BACKUP_PATH" ]; then
  echo "BACKUP_SWITCHER_APP=$BACKUP_PATH"
fi
