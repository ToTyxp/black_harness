#!/usr/bin/env sh
# Default-Deny-Write + 禁外联 + 宿主敏感凭证禁读 + 净室环境变量 内核隔离执行器：
# 1. 全局默认禁写一切路径，仅开放独立临时目录 $SCRATCH_REAL 与标准设备节点；
# 2. 禁止一切网络访问 (deny network*)，杜绝被测代码外传数据；
# 3. 禁止读取宿主敏感凭证与配置目录 (~/.config/codex-blackbox, ~/.gemini-codex-runs/logs, ~/.ssh, ~/.aws, ~/.gnupg, ~/.codex, ~/.netrc)；
# 4. 使用 env -i 剥离宿主导出的密钥环境变量，仅传入最小运行环境。
# 用法: run-readonly-check.sh <cand_src_dir> <command_string>

set -eu

CAND_DIR="${1:-}"
CMD_STR="${2:-}"

[ -d "$CAND_DIR" ] && [ -n "$CMD_STR" ] || {
  echo "Usage: $0 <cand_src_dir> <command_string>" >&2
  exit 64
}

CAND_REAL=$(python3 -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$CAND_DIR")
SCRATCH_RAW=$(mktemp -d "${TMPDIR:-/tmp}/cand-ro-scratch.XXXXXX")
SCRATCH_REAL=$(python3 -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$SCRATCH_RAW")

cleanup() {
  rm -rf "$SCRATCH_REAL"
}
trap cleanup EXIT INT TERM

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

SB_DENY_READ=$(python3 - <<'PY'
import os
paths = [
    os.path.expanduser("~/.config/codex-blackbox"),
    os.path.expanduser("~/.gemini-codex-runs/logs"),
    os.path.expanduser("~/.ssh"),
    os.path.expanduser("~/.aws"),
    os.path.expanduser("~/.gnupg"),
    os.path.expanduser("~/.codex"),
    os.path.expanduser("~/.kube"),
]
for env_k in ("CODEX_BLACKBOX_CONFIG_DIR", "CODEX_BLACKBOX_LOG_DIR"):
    v = os.environ.get(env_k, "").strip()
    if v:
        paths.append(os.path.expanduser(v))
seen = []
for p in paths:
    for cand in (os.path.abspath(p), os.path.realpath(p)):
        if cand and cand not in seen:
            seen.append(cand)
parts = [f'(subpath "{p}")' for p in seen]
netrc_p = os.path.abspath(os.path.expanduser("~/.netrc"))
parts.append(f'(literal "{netrc_p}")')
print(f"(deny file-read* {' '.join(parts)})")
PY
)

SB_PROFILE="(version 1)(allow default)(deny network*)(deny file-write*)(allow file-write* (subpath \"$SCRATCH_REAL\") (literal \"/dev/null\") (literal \"/dev/zero\") (literal \"/dev/tty\"))$SB_DENY_READ"

if ! /usr/bin/sandbox-exec -p "$SB_PROFILE" /usr/bin/true >/dev/null 2>&1; then
  echo "SANDBOX_UNAVAILABLE: 无法建立 Default-Deny-Write Seatbelt 内核隔离，停止执行并拒绝签票！" >&2
  exit 76
fi

CLEAN_PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"

set +e
(
  cd "$CAND_REAL" && \
  /usr/bin/env -i \
    PATH="$CLEAN_PATH" \
    HOME="$SCRATCH_REAL" \
    TMPDIR="$SCRATCH_REAL" \
    LANG="${LANG:-C.UTF-8}" \
    PYTHONDONTWRITEBYTECODE=1 \
    /usr/bin/sandbox-exec -p "$SB_PROFILE" /bin/sh -e -u -c "$CMD_STR"
)
RC=$?
set -e

AFTER_HASH=$(manifest_hash)
if [ "$BEFORE_HASH" != "$AFTER_HASH" ]; then
  echo "RO_VIOLATION: 候选树在测试/演示期间被篡改！" >&2
  exit 79
fi

exit "$RC"
