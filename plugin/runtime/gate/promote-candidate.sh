#!/usr/bin/env sh
# V7.0 专用裸发布库线性链验证与纯引用级原子 CAS 发布器：
# 1. 在与切档/暂停共用的排他锁保护下，复核工作区处于 strict && !paused；
# 2. 精确核验 B0..K..C_SHA 单父无分叉线性链、每节点 merge-tree 重放树等价、测试票、模块票与人工放行票；
# 3. 持锁期间直接执行裸库 git update-ref CAS 推进。
# 用法: promote-candidate.sh <work_repo> <release_bare_repo> <C_sha> <B0_sha>

set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
SCHEMA_PY=$(CDPATH= cd -- "$SCRIPT_DIR/../.." && pwd)/scripts/bbx_schema.py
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

python3 -B - "$WORK_REPO" "$RELEASE_BARE" "$C_SHA" "$B0_SHA" "$SCHEMA_PY" <<'PY'
import importlib.util, json, os, subprocess, sys

repo, release_bare, c_sha, b0_sha, schema_py = sys.argv[1:6]
repo_real = os.path.realpath(repo)
spec = importlib.util.spec_from_file_location("bbx_schema", schema_py)
bbx_schema = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bbx_schema)

common_raw = subprocess.check_output(["git", "-C", repo_real, "rev-parse", "--git-common-dir"], text=True).strip()
common_git = os.path.realpath(os.path.join(repo_real, common_raw))
receipts_root = os.path.join(common_git, "gate-receipts")

with bbx_schema.acquire_shared_locks(repo_real):
    # Verify workspace state has NOT been paused or switched away from strict!
    st_data = bbx_schema._load_state_unlocked()
    cur_st = bbx_schema.normalize_workspace_entry((st_data.get("workspaces") or {}).get(repo_real), repo_real)
    if cur_st["paused"] or cur_st["governance_mode"] != "strict":
        sys.stderr.write(
            f"PROMOTE_REJECT: 当前项目状态为 governance={cur_st['governance_mode']} paused={cur_st['paused']}，拒绝推进严格档候选！\n"
        )
        sys.exit(80)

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

    actual_tree = subprocess.check_output(["git", "-C", repo_real, "rev-parse", f"{c_sha}^{{tree}}"], text=True).strip()
    if actual_tree != manifest.get("tree_oid"):
        sys.stderr.write("PROMOTE_REJECT: 候选提交对象 C 的树与签票清单不一致！\n")
        sys.exit(82)

    # Verify complete linear single-parent chain B0 -> ... -> K -> ... -> C_SHA and exact merge-tree equivalence!
    linear_chain = manifest.get("linear_chain")
    contract_chain = manifest.get("contract_chain")
    if isinstance(linear_chain, list) and linear_chain:
        try:
            actual_full_chain = bbx_schema.verify_single_parent_chain(repo_real, b0_sha, c_sha, allow_empty=False)
        except bbx_schema.SchemaError as exc:
            sys.stderr.write(f"PROMOTE_REJECT: B0..C_SHA 不是合法的单父线性链 ({exc.message})！\n")
            sys.exit(82)
        expected_full_chain = list(contract_chain or []) + [n["replayed_sha"] for n in linear_chain]
        if actual_full_chain != expected_full_chain or linear_chain[-1]["replayed_sha"] != c_sha:
            sys.stderr.write("PROMOTE_REJECT: 实际 B0..C_SHA 提交序列与冻结清单不一致（检测到清单外提交或缺笔）！\n")
            sys.exit(82)
        for node in linear_chain:
            rep_sha = node["replayed_sha"]
            rep_par = node["replayed_parent_sha"]
            orig_sha = node["orig_sha"]
            orig_par = node["orig_parent_sha"]
            node_tree = subprocess.check_output(["git", "-C", repo_real, "rev-parse", f"{rep_sha}^{{tree}}"], text=True).strip()
            parents = subprocess.check_output(["git", "-C", repo_real, "rev-list", "--parents", "-n", "1", rep_sha], text=True).strip().split()[1:]
            if parents != [rep_par] or node_tree != node["tree_oid"]:
                sys.stderr.write(f"PROMOTE_REJECT: 节点 {rep_sha[:10]} 父提交或树与清单不符！\n")
                sys.exit(82)
            if rep_par == orig_par:
                if rep_sha != orig_sha:
                    sys.stderr.write(f"PROMOTE_REJECT: 首模块节点 {rep_sha[:10]} 未精确保持源提交 {orig_sha[:10]}！\n")
                    sys.exit(82)
            else:
                p_mt = subprocess.run(
                    ["git", "-C", repo_real, "merge-tree", "--write-tree", f"--merge-base={orig_par}", rep_par, orig_sha],
                    capture_output=True,
                    text=True,
                )
                if p_mt.returncode != 0 or p_mt.stdout.splitlines()[0].strip() != node["tree_oid"]:
                    sys.stderr.write(f"PROMOTE_REJECT: 重放节点 {rep_sha[:10]} 内容不等价于已验源提交 {orig_sha[:10]}！\n")
                    sys.exit(82)
    else:
        # Legacy v2 manifest fallback
        actual_parents = subprocess.check_output(["git", "-C", repo_real, "rev-list", "--parents", "-n", "1", c_sha], text=True).strip().split()[1:]
        if actual_parents != [b0_sha]:
            sys.stderr.write("PROMOTE_REJECT: 候选提交父对象与清单不匹配！\n")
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
        f"promote verified linear candidate {c_sha} from {b0_sha}",
        "refs/heads/main",
        c_sha,
        b0_sha,
    ])
    # Record bare_repo association in workspace state so subsequent strict->agile handoff stays aligned
    ws_entry = dict(cur_st)
    ws_entry.pop("migrated", None)
    if not ws_entry.get("bare_repo"):
        ws_entry["bare_repo"] = os.path.realpath(release_bare)
        st_data.setdefault("workspaces", {})[repo_real] = ws_entry
        bbx_schema._save_state_unlocked(st_data)
PY

printf 'PROMOTED_MAIN=%s\n' "$C_SHA"
