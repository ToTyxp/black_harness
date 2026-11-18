#!/usr/bin/env sh
# 在 100% 只读的候选源码与测试树上执行门禁或推进前演示，临时产物强制导向外部独立目录
# 用法: run-readonly-check.sh <cand_src_dir> <command_string>

set -eu

CAND_DIR="${1:-}"
CMD_STR="${2:-}"

[ -d "$CAND_DIR" ] && [ -n "$CMD_STR" ] || {
  echo "Usage: $0 <cand_src_dir> <command_string>" >&2
  exit 64
}

CAND_REAL=$(python3 -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$CAND_DIR")
SCRATCH_DIR=$(mktemp -d "${TMPDIR:-/tmp}/cand-ro-scratch.XXXXXX")

cleanup() {
  rm -rf "$SCRATCH_DIR"
}
trap cleanup EXIT INT TERM

# 递归剥离候选源码与测试树的一切写权限
chmod -R a-w "$CAND_REAL"

manifest_hash() {
  python3 - "$CAND_REAL" <<'PY'
import hashlib, os, sys
root = sys.argv[1]
h = hashlib.sha256()
for dp, dns, fns in os.walk(root):
    dns[:] = sorted(d for d in dns if d != ".git")
    for fn in sorted(fns):
        p = os.path.join(dp, fn)
        st = os.lstat(p)
        h.update(f"{os.path.relpath(p, root)}:{st.st_size}\n".encode())
        if os.path.isfile(p) and not os.path.islink(p):
            with open(p, "rb") as f:
                h.update(hashlib.sha256(f.read()).digest())
print(h.hexdigest())
PY
}

BEFORE_HASH=$(manifest_hash)

export TMPDIR="$SCRATCH_DIR"
export PYTHONDONTWRITEBYTECODE=1

# 若当前环境支持启用嵌套 macOS Seatbelt，则叠加内核级禁写策略；否则由 chmod -R a-w 强制拒绝写入
SB_PROFILE="(version 1)(allow default)(deny file-write* (subpath \"$CAND_REAL\"))"
if /usr/bin/sandbox-exec -p "$SB_PROFILE" /usr/bin/true >/dev/null 2>&1; then
  set +e
  (cd "$CAND_REAL" && /usr/bin/sandbox-exec -p "$SB_PROFILE" /bin/sh -c "$CMD_STR")
  RC=$?
  set -e
else
  set +e
  (cd "$CAND_REAL" && /bin/sh -c "$CMD_STR")
  RC=$?
  set -e
fi

AFTER_HASH=$(manifest_hash)
if [ "$BEFORE_HASH" != "$AFTER_HASH" ]; then
  echo "RO_VIOLATION: 候选树在测试/演示期间被篡改！" >&2
  exit 79
fi

exit "$RC"
