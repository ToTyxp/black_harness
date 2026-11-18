#!/usr/bin/env sh
# 专用裸发布库纯引用级原子 CAS 发布器（核验组装清单、测试票、持久策略账本双审票与人工放行票）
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

python3 - "$WORK_REPO" "$C_SHA" "$B0_SHA" <<'PY'
import json, os, subprocess, sys

repo, c_sha, b0_sha = sys.argv[1:4]
cand_dir = os.path.join(repo, ".git", "gate-receipts", "candidates")
rev_dir = os.path.join(repo, ".git", "gate-receipts", "reviews")
pol_dir = os.path.join(repo, ".git", "gate-receipts", "policy")

manifest_p = os.path.join(cand_dir, f"{c_sha}.manifest.json")
test_p = os.path.join(cand_dir, f"{c_sha}.test.json")
human_p = os.path.join(cand_dir, f"{c_sha}.human.json")

for label, p in (("manifest", manifest_p), ("test", test_p), ("human", human_p)):
    if not os.path.isfile(p):
        sys.stderr.write(f"PROMOTE_REJECT: 缺少候选 {c_sha} 的 {label} 票据 ({p})\n")
        sys.exit(81)

manifest = json.load(open(manifest_p, encoding="utf-8"))
t = json.load(open(test_p, encoding="utf-8"))
h = json.load(open(human_p, encoding="utf-8"))

k_sha = manifest.get("k_sha", "")
if manifest.get("candidate_sha") != c_sha or manifest.get("b0_sha") != b0_sha:
    sys.stderr.write("PROMOTE_REJECT: manifest 与当前 (C, B0) 不匹配！\n")
    sys.exit(82)

# Verify actual git commit object C_SHA matches manifest tree and parent B0
actual_tree = subprocess.check_output(["git", "-C", repo, "rev-parse", f"{c_sha}^{{tree}}"], text=True).strip()
actual_parents = subprocess.check_output(["git", "-C", repo, "rev-list", "--parents", "-n", "1", c_sha], text=True).strip().split()[1:]
if actual_tree != manifest.get("tree_oid") or actual_parents != [b0_sha]:
    sys.stderr.write("PROMOTE_REJECT: 候选提交对象 C 的树或父提交与签票清单不一致！\n")
    sys.exit(82)

if t.get("status") != "PASS" or t.get("candidate_sha") != c_sha or t.get("b0_sha") != b0_sha or t.get("k_sha") != k_sha:
    sys.stderr.write("PROMOTE_REJECT: 测试票据无效或与 (C, B0, K) 不匹配！\n")
    sys.exit(83)

if h.get("approved") is not True or h.get("candidate_sha") != c_sha or h.get("b0_sha") != b0_sha:
    sys.stderr.write("PROMOTE_REJECT: 人工确认票据未批准或与 (C, B0) 不匹配！\n")
    sys.exit(84)

# Re-verify every bound module receipt
mods = manifest.get("modules") or []
if not mods:
    sys.stderr.write("PROMOTE_REJECT: manifest 未包含任何绑定模块！\n")
    sys.exit(85)

for mod in mods:
    msha = mod["module_sha"]
    rp = os.path.join(rev_dir, f"{msha}.json")
    if not os.path.isfile(rp):
        sys.stderr.write(f"PROMOTE_REJECT: 缺失模块 {msha} 的评审票据！\n")
        sys.exit(86)
    r = json.load(open(rp, encoding="utf-8"))
    if (
        r.get("verdict") != "PASS"
        or r.get("module_id") != mod["module_id"]
        or r.get("tasks_rel_path") != mod["tasks_rel_path"]
        or r.get("b0_sha") != b0_sha
        or r.get("k_sha") != k_sha
        or r.get("module_sha") != msha
    ):
        sys.stderr.write(f"PROMOTE_REJECT: 模块 {msha} 评审票据校验不通过！\n")
        sys.exit(87)
    req_pol = mod["required_policy"]
    esc_p = os.path.join(repo, ".git", "gate-receipts", "escalations", f"{k_sha}__{mod['module_id']}.json")
    if os.path.isfile(esc_p):
        req_pol = "dual-judge"
    if req_pol == "dual-judge":
        judges = r.get("judges") or {}
        if r.get("effective_policy") != "dual-judge" or "astra_xhigh" not in judges or "carbon_high" not in judges:
            sys.stderr.write(f"PROMOTE_REJECT: 模块 {msha} 需要 dual-judge 双席票据（含组装后登记升档核验）！\n")
            sys.exit(88)

# Check persistent monotonic policy ledger for milestone / user spot-check candidate dual-judge requirement
need_cand_dj = False
for target in (k_sha, c_sha):
    pp = os.path.join(pol_dir, f"candidate_dual_judge_{target}.json")
    if os.path.isfile(pp):
        pdata = json.load(open(pp, encoding="utf-8"))
        if pdata.get("require_candidate_dual_judge") is True:
            need_cand_dj = True

if need_cand_dj:
    dj_p = os.path.join(cand_dir, f"{c_sha}.dual-judge.json")
    if not os.path.isfile(dj_p):
        sys.stderr.write(f"PROMOTE_REJECT: 持久策略账本要求对候选 {c_sha} 执行双盲重装评审，缺失 {dj_p}！\n")
        sys.exit(89)
    dj = json.load(open(dj_p, encoding="utf-8"))
    seats = dj.get("seats") or {}
    if (
        dj.get("candidate_sha") != c_sha
        or dj.get("b0_sha") != b0_sha
        or dj.get("verdict") != "PASS"
        or seats.get("astra_xhigh", {}).get("verdict") != "PASS"
        or seats.get("carbon_high", {}).get("verdict") != "PASS"
    ):
        sys.stderr.write(f"PROMOTE_REJECT: 候选 {c_sha} 的双盲重装评审票未包含同一 C_SHA 的双席 PASS！\n")
        sys.exit(90)
PY

git --git-dir="$RELEASE_BARE" cat-file -e "${C_SHA}^{commit}"

git --git-dir="$RELEASE_BARE" update-ref \
  -m "promote verified candidate $C_SHA from $B0_SHA" \
  refs/heads/main "$C_SHA" "$B0_SHA"

printf 'PROMOTED_MAIN=%s\n' "$C_SHA"
