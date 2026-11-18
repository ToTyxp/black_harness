#!/usr/bin/env sh
# Default-Deny-Write + 禁外联 + 全宿主目录默认禁读 ($HOME 白名单化) + 净室环境变量 内核隔离执行器：
# 1. 全局默认禁写一切路径，仅开放独立临时目录 $SCRATCH_REAL 与标准设备节点；
# 2. 禁止一切网络访问 (deny network*)；
# 3. 默认禁读整个宿主主目录 $REAL_HOME（彻底封堵 ~/.git-credentials、~/.config/gh/hosts.yml、~/.ssh、~/.aws、~/.npmrc 等一切用户私有文件），
#    仅对被测快照 $CAND_REAL、临时目录 $SCRATCH_REAL 及只读语言工具链目录放行读取；
# 4. 使用 env -i 剥离宿主导出的密钥环境变量。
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

SB_RULES=$(python3 - "$CAND_REAL" "$SCRATCH_REAL" <<'PY'
import os, sys

cand_real, scratch_real = sys.argv[1], sys.argv[2]
real_home = os.path.realpath(os.path.expanduser("~"))
abs_home = os.path.abspath(os.path.expanduser("~"))

home_roots = []
for h in (abs_home, real_home):
    if h and h not in home_roots:
        home_roots.append(h)

deny_home = " ".join(f'(subpath "{h}")' for h in home_roots)
allow_meta = " ".join(f'(literal "{h}")' for h in home_roots)

allow_subpaths = [cand_real, scratch_real]
# Allow ONLY read-only toolchain binary/runtime subdirs (NEVER ~/.cargo root which holds ~/.cargo/credentials.toml!)
for tc in (
    "~/.local/bin",
    "~/.local/share/uv/python",
    "~/.local/share/uv/tools",
    "~/.cargo/bin",
    "~/.rustup/toolchains",
    "~/.volta/bin",
    "~/.volta/tools",
    "~/.bun/bin",
    "~/.nvm/versions",
    "~/.pyenv/versions",
):
    p = os.path.expanduser(tc)
    for resolved in (os.path.abspath(p), os.path.realpath(p)):
        if resolved and resolved not in allow_subpaths:
            allow_subpaths.append(resolved)
allow_read = " ".join('(subpath "{}")'.format(p) for p in allow_subpaths)

# Re-deny sensitive plugin config/log overrides and package-manager credentials even if symlinked
strict_deny = []
for p in (
    os.path.expanduser("~/.config/codex-blackbox"),
    os.path.expanduser("~/.gemini-codex-runs/logs"),
    os.path.expanduser("~/.cargo/credentials"),
    os.path.expanduser("~/.cargo/credentials.toml"),
    os.path.expanduser("~/.local/share/uv/credentials"),
    os.environ.get("CODEX_BLACKBOX_CONFIG_DIR", "").strip(),
    os.environ.get("CODEX_BLACKBOX_LOG_DIR", "").strip(),
):
    if p:
        ep = os.path.expanduser(p)
        for resolved in (os.path.abspath(ep), os.path.realpath(ep)):
            if resolved and resolved not in strict_deny:
                strict_deny.append(resolved)
re_items = " ".join('(subpath "{}")'.format(p) for p in strict_deny)
re_deny = "(deny file-read* {})".format(re_items) if re_items else ""

print(
    f"(deny file-read* {deny_home})"
    f"(allow file-read-metadata {allow_meta})"
    f"(allow file-read* {allow_read})"
    f"{re_deny}"
)
PY
)

SB_PROFILE="(version 1)(allow default)(deny network*)(deny file-write*)(allow file-write* (subpath \"$SCRATCH_REAL\") (literal \"/dev/null\") (literal \"/dev/zero\") (literal \"/dev/tty\"))$SB_RULES"

if ! /usr/bin/sandbox-exec -p "$SB_PROFILE" /usr/bin/true >/dev/null 2>&1; then
  echo "SANDBOX_UNAVAILABLE: 无法建立 Default-Deny-Write Seatbelt 内核隔离，停止执行并拒绝签票！" >&2
  exit 76
fi

REAL_HOME_DIR=$(python3 -c 'import os; print(os.path.realpath(os.path.expanduser("~")))')
CLEAN_PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:$REAL_HOME_DIR/.local/bin:$REAL_HOME_DIR/.cargo/bin:$REAL_HOME_DIR/.volta/bin:$REAL_HOME_DIR/.bun/bin"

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
