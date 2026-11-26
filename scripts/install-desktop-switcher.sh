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

replace_app() {
  python3 - "$1" "$2" <<'PY_REPLACE_APP'
import ctypes
import errno
import os
import shutil
import sys
import tempfile

RENAME_SWAP = 0x00000002


def swap_existing_app(stage_app, target_app):
    if sys.platform != "darwin":
        return False

    renamex_np = ctypes.CDLL(None, use_errno=True).renamex_np
    renamex_np.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint)
    renamex_np.restype = ctypes.c_int
    if renamex_np(os.fsencode(stage_app), os.fsencode(target_app), RENAME_SWAP) == 0:
        return True

    error = ctypes.get_errno()
    if error in (errno.ENOTSUP, errno.EOPNOTSUPP, errno.EXDEV):
        return False
    raise OSError(error, os.strerror(error), stage_app, None, target_app)


def replace_with_rollback(stage_app, target_app):
    # Keep the copy outside the staging directory so shell cleanup preserves it
    # if the previous app cannot be moved back into place.
    rollback_dir = tempfile.mkdtemp(
        prefix=".Codex Proxy Switcher.rollback.", dir=os.path.dirname(target_app) or ".",
    )
    previous_app = os.path.join(rollback_dir, "previous.app")
    try:
        os.rename(target_app, previous_app)
        os.rename(stage_app, target_app)
    except BaseException:
        try:
            if os.path.lexists(previous_app) and not os.path.lexists(target_app):
                os.rename(previous_app, target_app)
        finally:
            if os.path.lexists(previous_app):
                print(f"无法恢复到 {target_app}，原应用保留在 {previous_app}", file=sys.stderr)
            else:
                os.rmdir(rollback_dir)
        raise
    shutil.rmtree(rollback_dir)


def replace_app(stage_app, target_app):
    target_app = os.fspath(target_app).rstrip(os.sep) or os.sep
    if not os.path.lexists(target_app):
        os.rename(stage_app, target_app)
    elif swap_existing_app(stage_app, target_app):
        if os.path.islink(stage_app) or not os.path.isdir(stage_app):
            os.unlink(stage_app)
        else:
            shutil.rmtree(stage_app)
    else:
        replace_with_rollback(stage_app, target_app)


if __name__ == "__main__":
    replace_app(*sys.argv[1:])
PY_REPLACE_APP
}

git -C "$REPO_ROOT" cat-file -e "${COMMIT_SHA}:plugin/switcher/proxy_switcher.py" || {
  echo "SWITCHER_INSTALL_REJECT: 提交 ($COMMIT_SHA) 中不存在 plugin/switcher/proxy_switcher.py" >&2
  exit 65
}
git -C "$REPO_ROOT" cat-file -e "${COMMIT_SHA}:plugin/switcher/main.applescript" || {
  echo "SWITCHER_INSTALL_REJECT: 提交 ($COMMIT_SHA) 中不存在 plugin/switcher/main.applescript" >&2
  exit 65
}

WORK_TMP=$(mktemp -d "${TMPDIR:-/tmp}/switcher-build.XXXXXX")
DEST_STAGE_DIR=""
cleanup() {
  if [ -n "$DEST_STAGE_DIR" ]; then
    rm -rf "$DEST_STAGE_DIR"
  fi
  rm -rf "$WORK_TMP"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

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

DEST_APP=${BUILD_ONLY_OUT:-$TARGET_APP}
DEST_DIR=$(dirname -- "$DEST_APP")
mkdir -p -- "$DEST_DIR"
DEST_STAGE_DIR=$(mktemp -d "$DEST_DIR/.Codex Proxy Switcher.staging.XXXXXX")
STAGE_IN_DEST="$DEST_STAGE_DIR/Codex Proxy Switcher.app"
/usr/bin/ditto "$STAGE_APP" "$STAGE_IN_DEST"
/usr/bin/codesign --verify --deep --strict "$STAGE_IN_DEST"

BACKUP_PATH=""
if [ -z "$BUILD_ONLY_OUT" ]; then
  mkdir -p "$BACKUP_DIR"
  chmod 700 "$BACKUP_DIR"
  if [ -d "$TARGET_APP" ]; then
    TS=$(date +%Y%m%d-%H%M%S)
    BACKUP_PATH="$BACKUP_DIR/Codex Proxy Switcher.app.bak-$TS"
    /usr/bin/ditto "$TARGET_APP" "$BACKUP_PATH"
    /usr/bin/codesign --verify --deep --strict "$BACKUP_PATH"
  fi
fi

replace_app "$STAGE_IN_DEST" "$DEST_APP"
/usr/bin/codesign --verify --deep --strict "$DEST_APP"

if [ -n "$BUILD_ONLY_OUT" ]; then
  echo "BUILT_SWITCHER_APP=$DEST_APP"
else
  echo "INSTALLED_SWITCHER_APP=$DEST_APP"
fi
echo "VERIFIED_SOURCE_SHA=$COMMIT_SHA"
echo "PROXY_SWITCHER_PY_SHA256=$ACTUAL_PY_SHA"
if [ -n "$BACKUP_PATH" ]; then
  echo "BACKUP_SWITCHER_APP=$BACKUP_PATH"
fi
