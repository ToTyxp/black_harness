#!/usr/bin/env sh
# 针对已冻结的唯一线性候选 C_SHA 执行全量门禁（在 Default-Deny-Write + 凭证禁读 Seatbelt 沙箱中执行）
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

COMMON_GIT=$(python3 -c 'import os,subprocess,sys; r=os.path.realpath(sys.argv[1]); cg=subprocess.check_output(["git","-C",r,"rev-parse","--git-common-dir"],text=True).strip(); print(os.path.realpath(os.path.join(r,cg)))' "$WORK_REPO")
MANIFEST="$COMMON_GIT/gate-receipts/candidates/${C_SHA}.manifest.json"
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

python3 -B - "$MANIFEST" "$SCRIPT_DIR/run-readonly-check.sh" "$CAND_RO_DIR" <<'PY'
import json, subprocess, sys

manifest_path, ro_check_sh, cand_ro_dir = sys.argv[1:4]
m = json.load(open(manifest_path, encoding="utf-8"))
seen = []
for mod in m["modules"]:
    cmd = mod["full_gate_cmd"]
    if cmd and cmd not in seen:
        seen.append(cmd)
if not seen:
    sys.stderr.write("CANDIDATE_TEST_REJECT: 清单中不存在可执行的 Full Candidate Gate 命令！\n")
    sys.exit(71)
for cmd in seen:
    rc = subprocess.call([ro_check_sh, cand_ro_dir, cmd])
    if rc != 0:
        sys.exit(rc)
PY

python3 - "$MANIFEST" "$COMMON_GIT/gate-receipts/candidates/${C_SHA}.test.json" <<'PY'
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
