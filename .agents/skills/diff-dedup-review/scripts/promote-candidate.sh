#!/usr/bin/env sh
# 专用裸发布库纯引用级原子 CAS 发布器（三票缺一不可，绝不执行 git checkout -f 触碰用户工作区）
# 用法: promote-candidate.sh <work_repo> <release_bare_repo> <C_sha> <B0_sha>

set -eu

WORK_REPO="${1:-}"
RELEASE_BARE="${2:-}"
C_SHA="${3:-}"
B0_SHA="${4:-}"

is_40_hex() {
  printf '%s' "$1" | grep -Eq '^[0-9a-f]{40}$'
}

[ -d "$WORK_REPO" ] && [ -d "$RELEASE_BARE" ] && is_40_hex "$C_SHA" && is_40_hex "$B0_SHA" || {
  echo "Usage: $0 <work_repo> <release_bare_repo> <40-char-C-sha> <40-char-B0-sha>" >&2
  exit 64
}

IS_BARE=$(git --git-dir="$RELEASE_BARE" rev-parse --is-bare-repository)
if [ "$IS_BARE" != "true" ]; then
  echo "PROMOTE_REJECT: 发布目标库 [$RELEASE_BARE] 必须是无检出工作区的专用裸仓库 (bare repo)！" >&2
  exit 80
fi

TEST_RECEIPT="$WORK_REPO/.git/gate-receipts/candidates/${C_SHA}.test.json"
HUMAN_RECEIPT="$WORK_REPO/.git/gate-receipts/candidates/${C_SHA}.human.json"

[ -f "$TEST_RECEIPT" ] || { echo "PROMOTE_REJECT: 缺少只读候选测试绿票 ($TEST_RECEIPT)" >&2; exit 81; }
[ -f "$HUMAN_RECEIPT" ] || { echo "PROMOTE_REJECT: 缺少针对同一候选 C ($C_SHA) 的推进前人工确认票据！" >&2; exit 82; }

# 核验测试票据、全部模块固定 SHA 评审票据、以及同一 C 的人工放行票据全部有效且严丝合缝
python3 - "$WORK_REPO" "$C_SHA" "$B0_SHA" "$TEST_RECEIPT" "$HUMAN_RECEIPT" <<'PY'
import json, os, sys

repo, c_sha, b0_sha, test_p, human_p = sys.argv[1:6]
t = json.load(open(test_p, encoding="utf-8"))
h = json.load(open(human_p, encoding="utf-8"))

if t.get("status") != "PASS" or t.get("candidate_sha") != c_sha or t.get("b0_sha") != b0_sha:
    sys.stderr.write("PROMOTE_REJECT: 测试票据与当前 (C, B0) 不匹配！\n")
    sys.exit(83)

if h.get("approved") is not True or h.get("candidate_sha") != c_sha or h.get("b0_sha") != b0_sha:
    sys.stderr.write("PROMOTE_REJECT: 人工确认票据未批准或与当前 (C, B0) 不匹配！\n")
    sys.exit(84)

mods = t.get("module_shas") or []
if not mods:
    sys.stderr.write("PROMOTE_REJECT: 测试票据未记录任何模块固定 SHA！\n")
    sys.exit(85)

k_sha = t.get("k_sha")
for msha in mods:
    rp = os.path.join(repo, ".git", "gate-receipts", "reviews", f"{msha}.json")
    if not os.path.isfile(rp):
        sys.stderr.write(f"PROMOTE_REJECT: 缺失模块 {msha} 的评审票据！\n")
        sys.exit(86)
    r = json.load(open(rp, encoding="utf-8"))
    if r.get("verdict") != "PASS" or r.get("module_sha") != msha or r.get("k_sha") != k_sha:
        sys.stderr.write(f"PROMOTE_REJECT: 模块 {msha} 评审票据无效或非 PASS！\n")
        sys.exit(87)
PY

# 确保对象存在于裸发布库
git --git-dir="$RELEASE_BARE" cat-file -e "${C_SHA}^{commit}"

# 纯引用级原子 Compare-And-Swap：若 refs/heads/main 已不再等于 B0_SHA，Git 内核锁直接原子失败退出
git --git-dir="$RELEASE_BARE" update-ref \
  -m "promote verified candidate $C_SHA from $B0_SHA" \
  refs/heads/main "$C_SHA" "$B0_SHA"

printf 'PROMOTED_MAIN=%s\n' "$C_SHA"
