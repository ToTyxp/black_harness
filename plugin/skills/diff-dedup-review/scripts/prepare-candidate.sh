#!/usr/bin/env sh
# 针对已冻结的唯一候选 C_SHA 执行全量门禁（测试命令严格从 K 契约提取，在 Default-Deny-Write Seatbelt 沙箱中执行）
# 用法: prepare-candidate.sh <work_repo> <C_sha>

set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
WORK_REPO="${1:-}"
C_SHA="${2:-}"

is_40_hex() {
  printf '%s' "$1" | grep -Eq '^[0-9a-f]{40}$'
}

[ -d "$WORK_REPO" ] && is_40_hex "$C_SHA" || {
  echo "Usage: $0 <work_repo> <40-char-C-sha>" >&2
  exit 64
}

MANIFEST="$WORK_REPO/.git/gate-receipts/candidates/${C_SHA}.manifest.json"
[ -f "$MANIFEST" ] || {
  echo "CANDIDATE_TEST_REJECT: 找不到候选 $C_SHA 的组装清单 ($MANIFEST)，请先运行 assemble-candidate.sh" >&2
  exit 70
}

CAND_RO_DIR=$(mktemp -d "${TMPDIR:-/tmp}/cand-readonly-tree.XXXXXX")
cleanup() {
  if [ -d "$CAND_RO_DIR" ]; then
    chmod -R u+w "$CAND_RO_DIR" 2>/dev/null || true
    rm -rf "$CAND_RO_DIR"
  fi
}
trap cleanup EXIT INT TERM

git -C "$WORK_REPO" archive "$C_SHA" | tar -x -C "$CAND_RO_DIR"

# 依次在 Default-Deny-Write Seatbelt 只读沙箱中执行 K 中各模块声明的所有去重 Full Candidate Gate 命令
FULL_CMDS=$(python3 - "$MANIFEST" <<'PY'
import json, sys
m = json.load(open(sys.argv[1], encoding="utf-8"))
seen = []
for mod in m["modules"]:
    cmd = mod["full_gate_cmd"]
    if cmd not in seen:
        seen.append(cmd)
for c in seen:
    print(c)
PY
)

IFS='
'
for cmd in $FULL_CMDS; do
  [ -n "$cmd" ] || continue
  "$SCRIPT_DIR/run-readonly-check.sh" "$CAND_RO_DIR" "$cmd"
done
unset IFS

python3 - "$MANIFEST" "$WORK_REPO/.git/gate-receipts/candidates/${C_SHA}.test.json" <<'PY'
import datetime as dt, json, sys
m = json.load(open(sys.argv[1], encoding="utf-8"))
with open(sys.argv[2], "w", encoding="utf-8") as f:
    json.dump({
        "b0_sha": m["b0_sha"],
        "k_sha": m["k_sha"],
        "candidate_sha": m["candidate_sha"],
        "tree_oid": m["tree_oid"],
        "status": "PASS",
        "verified_at": dt.datetime.now(dt.timezone.utc).isoformat(),
    }, f, indent=2)
PY

printf 'CANDIDATE_VERIFIED=%s\n' "$C_SHA"
