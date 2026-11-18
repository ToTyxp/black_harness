#!/usr/bin/env sh
# 专用裸发布库纯引用级原子 CAS 发布器：
# 1. 在排他锁 .policy.lock 保护下复核组装清单、测试票、schema_version==2 双席票据与并发升档账本；
# 2. 持锁期间直接完成裸库 git update-ref CAS，彻底消除策略登记与 main 推进之间的竞态窗口 (P1-05)。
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

python3 -B - "$WORK_REPO" "$RELEASE_BARE" "$C_SHA" "$B0_SHA" <<'PY'
import fcntl, json, os, subprocess, sys

repo, release_bare, c_sha, b0_sha = sys.argv[1:5]
receipts_root = os.path.join(os.path.realpath(repo), ".git", "gate-receipts")
os.makedirs(receipts_root, exist_ok=True)
lock_fd = os.open(os.path.join(receipts_root, ".policy.lock"), os.O_CREAT | os.O_RDWR, 0o600)

try:
    fcntl.flock(lock_fd, fcntl.LOCK_EX)

    cand_dir = os.path.join(receipts_root, "candidates")
    rev_dir = os.path.join(receipts_root, "reviews")
    pol_dir = os.path.join(receipts_root, "policy")
    esc_dir = os.path.join(receipts_root, "escalations")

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

    actual_tree = subprocess.check_output(["git", "-C", repo, "rev-parse", f"{c_sha}^{{tree}}"], text=True).strip()
    actual_parents = subprocess.check_output(["git", "-C", repo, "rev-list", "--parents", "-n", "1", c_sha], text=True).strip().split()[1:]
    if actual_tree != manifest.get("tree_oid") or actual_parents != [b0_sha]:
        sys.stderr.write("PROMOTE_REJECT: 候选提交对象 C 的树或父提交与签票清单不一致！\n")
        sys.exit(82)

    if t.get("status") != "PASS" or t.get("candidate_sha") != c_sha or t.get("b0_sha") != b0_sha or t.get("k_sha") != k_sha:
        sys.stderr.write("PROMOTE_REJECT: 测试票据无效或与 (C, B0, K) 不匹配！\n")
        sys.exit(83)

    if h.get("schema_version") != 2 or h.get("approved") is not True or h.get("candidate_sha") != c_sha or h.get("b0_sha") != b0_sha:
        sys.stderr.write("PROMOTE_REJECT: 人工确认票据未批准、版本过旧或与 (C, B0) 不匹配！\n")
        sys.exit(84)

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
            r.get("schema_version") != 2
            or r.get("verdict") != "PASS"
            or r.get("module_id") != mod["module_id"]
            or r.get("tasks_rel_path") != mod["tasks_rel_path"]
            or r.get("b0_sha") != b0_sha
            or r.get("k_sha") != k_sha
            or r.get("module_sha") != msha
        ):
            sys.stderr.write(f"PROMOTE_REJECT: 模块 {msha} 评审票据校验不通过或版本低于 v2！\n")
            sys.exit(87)
        req_pol = mod["required_policy"]
        if os.path.isfile(os.path.join(esc_dir, f"{k_sha}__{mod['module_id']}.json")):
            req_pol = "dual-judge"
        if req_pol == "dual-judge":
            judges = r.get("judges") or {}
            if r.get("effective_policy") != "dual-judge" or "astra_xhigh" not in judges or "carbon_high" not in judges:
                sys.stderr.write(f"PROMOTE_REJECT: 模块 {msha} 需要 v2 双席 dual-judge 票据！\n")
                sys.exit(88)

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
            dj.get("schema_version") != 2
            or dj.get("candidate_sha") != c_sha
            or dj.get("b0_sha") != b0_sha
            or dj.get("verdict") != "PASS"
            or seats.get("astra_xhigh", {}).get("verdict") != "PASS"
            or seats.get("carbon_high", {}).get("verdict") != "PASS"
        ):
            sys.stderr.write(f"PROMOTE_REJECT: 候选 {c_sha} 的双盲重装评审票未包含同一 C_SHA 的 v2 双席 PASS！\n")
            sys.exit(90)

    subprocess.check_call(["git", f"--git-dir={release_bare}", "cat-file", "-e", f"{c_sha}^{{commit}}"])
    subprocess.check_call([
        "git",
        f"--git-dir={release_bare}",
        "update-ref",
        "-m",
        f"promote verified candidate {c_sha} from {b0_sha}",
        "refs/heads/main",
        c_sha,
        b0_sha,
    ])
finally:
    fcntl.flock(lock_fd, fcntl.LOCK_UN)
    os.close(lock_fd)
PY

printf 'PROMOTED_MAIN=%s\n' "$C_SHA"
