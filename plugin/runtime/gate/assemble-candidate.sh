#!/usr/bin/env sh
# V7.0 线性提交链候选组装器（消除单提交压扁，保留 B0 -> K -> 各模块原子步进链 -> C_SHA，强验批次齐备与 merge-tree 重放树等价）
# 用法:
#   assemble-candidate.sh <work_repo> <release_bare_repo> <B0_sha> <K_sha> <mod_id:tasks_rel:mod_sha> [...]

set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
SCHEMA_PY=$(CDPATH= cd -- "$SCRIPT_DIR/../.." && pwd)/scripts/bbx_schema.py
WORK_REPO="${1:-}"
RELEASE_BARE="${2:-}"
B0_SHA="${3:-}"
K_SHA="${4:-}"

[ "$#" -ge 5 ] || {
  echo "Usage: $0 <work_repo> <release_bare_repo> <B0_sha> <K_sha> <mod_id:tasks_rel:mod_sha> [...]" >&2
  exit 64
}
shift 4

is_40_hex() {
  printf '%s' "$1" | grep -Eq '^[0-9a-f]{40}$'
}

is_40_hex "$B0_SHA" || { echo "Error: B0_sha 必须是 40 位固定 Commit SHA" >&2; exit 64; }
is_40_hex "$K_SHA" || { echo "Error: K_sha 必须是 40 位固定 Commit SHA" >&2; exit 64; }

CUR_MAIN=$(git --git-dir="$RELEASE_BARE" rev-parse --verify refs/heads/main)
if [ "$CUR_MAIN" != "$B0_SHA" ]; then
  echo "CANDIDATE_REJECT: 裸发布库当前 main ($CUR_MAIN) 不等于传入基线 B0 ($B0_SHA)" >&2
  exit 70
fi

C_SHA=$(python3 -B - "$WORK_REPO" "$RELEASE_BARE" "$B0_SHA" "$K_SHA" "$SCRIPT_DIR/audit-diff.sh" "$SCHEMA_PY" "$@" <<'PY'
import datetime as dt, importlib.util, json, os, re, subprocess, sys

repo, release_bare, b0_sha, k_sha, audit_sh, schema_py = sys.argv[1:7]
specs = sys.argv[7:]

spec_mod = importlib.util.spec_from_file_location("bbx_schema", schema_py)
bbx_schema = importlib.util.module_from_spec(spec_mod)
spec_mod.loader.exec_module(bbx_schema)

try:
    contract_chain = bbx_schema.verify_single_parent_chain(repo, b0_sha, k_sha, allow_empty=False)
except bbx_schema.SchemaError as exc:
    sys.stderr.write(f"STALE_CONTRACT_BASE: B0..K 契约前缀不合法 ({exc.code}: {exc.message})！\n")
    sys.exit(71)

common_raw = subprocess.check_output(["git", "-C", repo, "rev-parse", "--git-common-dir"], text=True).strip()
common_git = os.path.realpath(os.path.join(repo, common_raw))

# Discover ALL required modules frozen in K for baseline B0 (catches omitted module even without TODO stubs!)
required_mods = set()
k_files = subprocess.check_output(
    ["git", "-C", repo, "-c", "core.quotepath=false", "ls-tree", "-r", "--name-only", k_sha, "--", "openspec/changes"],
    text=True,
).splitlines()
for kf in k_files:
    if kf.endswith("/tasks.md") and "/TEMPLATE/" not in kf:
        try:
            kt_raw = subprocess.check_output(["git", "-C", repo, "show", f"{k_sha}:{kf}"], text=True)
            kpkt = bbx_schema.parse_tasks_packet(kt_raw)
            if kpkt["baseline_sha"] == b0_sha and kpkt["module_id"]:
                required_mods.add(kpkt["module_id"])
            for rm in kpkt["required_modules"]:
                required_mods.add(rm)
        except Exception:
            pass

shared_paths = set()
for ref_sha in (b0_sha, k_sha):
    try:
        sp_raw = subprocess.check_output(["git", "-C", repo, "show", f"{ref_sha}:openspec/shared-prelude.md"], text=True, stderr=subprocess.DEVNULL)
        for line in sp_raw.splitlines():
            if line.startswith("|") and not line.startswith("| :---"):
                cols = [c.strip().strip("\x60").strip() for c in line.split("|")[1:-1]]
                if len(cols) >= 2:
                    cand_p = cols[1]
                    if cand_p and "/" in cand_p and "..." not in cand_p and not cand_p.startswith("<") and cand_p != "所在路径":
                        shared_paths.add(cand_p)
    except subprocess.CalledProcessError:
        pass

diff_b0_k = set(subprocess.check_output(["git", "-C", repo, "-c", "core.quotepath=false", "diff", "--no-renames", "--name-only", b0_sha, k_sha], text=True).splitlines())

seen_mods = set()
seen_tasks = set()
entries = []

for sp in specs:
    parts = sp.split(":")
    if len(parts) != 3:
        sys.stderr.write(f"CANDIDATE_REJECT: 模块参数必须为 'module_id:tasks_rel:module_sha'，收到 '{sp}'\n")
        sys.exit(71)
    mod_id, tasks_rel, mod_sha = parts
    if not bbx_schema.HEX40_RE.match(mod_sha):
        sys.stderr.write(f"CANDIDATE_REJECT: 拒绝非 40 位固定 SHA: '{mod_sha}'\n")
        sys.exit(71)
    if mod_id in seen_mods or tasks_rel in seen_tasks:
        sys.stderr.write(f"CANDIDATE_REJECT: 检测到重复的 module_id 或 tasks_rel: '{sp}'\n")
        sys.exit(72)
    seen_mods.add(mod_id)
    seen_tasks.add(tasks_rel)

    try:
        mod_chain = bbx_schema.verify_single_parent_chain(repo, k_sha, mod_sha, allow_empty=False)
    except bbx_schema.SchemaError as exc:
        sys.stderr.write(f"CANDIDATE_REJECT: 模块 '{mod_id}' K..MOD_SHA 链不合法 ({exc.message})！\n")
        sys.exit(71)

    raw = subprocess.check_output(["git", "-C", repo, "show", f"{k_sha}:{tasks_rel}"], text=True)
    pkt = bbx_schema.parse_tasks_packet(raw)
    for rm in pkt["required_modules"]:
        required_mods.add(rm)

    decl_mod = pkt["module_id"]
    decl_b0 = pkt["baseline_sha"]
    w_tier = pkt["worker_tier"]
    r_pol = "fast-gate" if pkt["review_policy"] == "squad-review" else pkt["review_policy"]

    if decl_b0 != b0_sha:
        sys.stderr.write(
            f"STALE_CONTRACT_BASE: 模块 '{mod_id}' 在 K 中登记的基线为 '{decl_b0}'，与当前发布基线 '{b0_sha}' 不一致！\n"
        )
        sys.exit(73)
    if decl_mod != mod_id or w_tier not in ("sol", "astra") or r_pol not in ("fast-gate", "dual-judge"):
        sys.stderr.write(f"CANDIDATE_REJECT: 模块 '{mod_id}' 任务包元数据不匹配或策略非法！\n")
        sys.exit(74)

    full_cmd = pkt["full_gate_cmd"]
    if not full_cmd:
        sys.stderr.write(f"CANDIDATE_REJECT: 模块 '{mod_id}' 在 K 中未定义有效的 Full Candidate Gate 命令！\n")
        sys.exit(75)

    req_pol = "dual-judge" if (r_pol == "dual-judge" or w_tier == "astra") else "fast-gate"
    if os.path.isfile(os.path.join(common_git, "gate-receipts", "escalations", f"{k_sha}__{mod_id}.json")):
        req_pol = "dual-judge"
    diff_k_m = set(subprocess.check_output(["git", "-C", repo, "-c", "core.quotepath=false", "diff", "--no-renames", "--name-only", k_sha, mod_sha], text=True).splitlines())
    if shared_paths.intersection(diff_b0_k.union(diff_k_m)):
        req_pol = "dual-judge"

    audit_cmd = [audit_sh] + (["--fail-on-smells"] if req_pol == "fast-gate" else []) + [repo, k_sha, mod_sha, tasks_rel]
    if subprocess.run(audit_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode != 0:
        sys.stderr.write(f"CANDIDATE_REJECT: 模块 '{mod_id}' ({mod_sha}) 未通过单模块独立边界或硬编码审计！\n")
        sys.exit(76)

    rp = os.path.join(common_git, "gate-receipts", "reviews", f"{mod_sha}.json")
    if not os.path.isfile(rp):
        sys.stderr.write(f"CANDIDATE_REJECT: 缺少模块 '{mod_id}' ({mod_sha}) 的验证票据！\n")
        sys.exit(77)
    rdata = json.load(open(rp, encoding="utf-8"))
    if (
        rdata.get("schema_version") != 2
        or rdata.get("verdict") != "PASS"
        or rdata.get("module_id") != mod_id
        or rdata.get("tasks_rel_path") != tasks_rel
        or rdata.get("b0_sha") != b0_sha
        or rdata.get("k_sha") != k_sha
        or rdata.get("module_sha") != mod_sha
    ):
        sys.stderr.write(f"CANDIDATE_REJECT: 模块 '{mod_id}' 票据身份绑定校验失败！\n")
        sys.exit(78)
    if req_pol == "dual-judge":
        judges = rdata.get("judges") or {}
        if rdata.get("effective_policy") != "dual-judge" or "astra_xhigh" not in judges or "carbon_high" not in judges:
            sys.stderr.write(f"REVIEW_TIER_MISMATCH: 模块 '{mod_id}' 强制要求 dual-judge，拒绝凭 fast-gate 票组装！\n")
            sys.exit(79)

    entries.append({
        "module_id": mod_id,
        "tasks_rel_path": tasks_rel,
        "module_sha": mod_sha,
        "commit_chain": mod_chain,
        "allowed_scope": pkt["allowed_scope"],
        "protected_contracts": pkt["protected_contracts"],
        "required_policy": req_pol,
        "full_gate_cmd": full_cmd,
    })

if required_mods and seen_mods != required_mods:
    missing = sorted(required_mods - seen_mods)
    extra = sorted(seen_mods - required_mods)
    sys.stderr.write(
        f"CANDIDATE_REJECT: 传入模块集合与契约 K 冻结的批次模块集合不一致 (missing={missing}, extra={extra})！\n"
    )
    sys.exit(80)

# Deterministic linear replay onto K_SHA using `git merge-tree --write-tree` (preserves atomic commit chain!)
cur_parent = k_sha
linear_chain = []

for mod in entries:
    orig_prev = k_sha
    for orig_sha in mod["commit_chain"]:
        if cur_parent == orig_prev:
            replayed_sha = orig_sha
            new_tree = subprocess.check_output(["git", "-C", repo, "rev-parse", f"{orig_sha}^{{tree}}"], text=True).strip()
        else:
            p_mt = subprocess.run(
                [
                    "git", "-C", repo, "merge-tree", "--write-tree",
                    f"--merge-base={orig_prev}", cur_parent, orig_sha,
                ],
                capture_output=True,
                text=True,
            )
            if p_mt.returncode != 0:
                sys.stderr.write(
                    f"CANDIDATE_REJECT: 线性重放模块 '{mod['module_id']}' 提交 {orig_sha[:10]} 发生合并冲突！\n{p_mt.stderr}\n"
                )
                sys.exit(81)
            new_tree = p_mt.stdout.splitlines()[0].strip()

            # Verify replayed delta matches exact file set of orig_prev -> orig_sha
            orig_files = set(subprocess.check_output(["git", "-C", repo, "-c", "core.quotepath=false", "diff-tree", "-r", "--name-only", "--no-commit-id", orig_prev, orig_sha], text=True).splitlines())
            rep_files = set(subprocess.check_output(["git", "-C", repo, "-c", "core.quotepath=false", "diff-tree", "-r", "--name-only", "--no-commit-id", cur_parent, new_tree], text=True).splitlines())
            if orig_files != rep_files:
                sys.stderr.write(f"CANDIDATE_REJECT: 重放提交 {orig_sha[:10]} 变更路径集与源提交不一致！\n")
                sys.exit(81)

            meta_raw = subprocess.check_output(
                ["git", "-C", repo, "log", "-n", "1", "--format=%an%x00%ae%x00%ai%x00%cn%x00%ce%x00%ci%x00%B", orig_sha],
                text=True,
            )
            an, ae, ad, cn, ce, cd, msg_body = meta_raw.split("\x00", 6)
            env = {
                **os.environ,
                "GIT_AUTHOR_NAME": an,
                "GIT_AUTHOR_EMAIL": ae,
                "GIT_AUTHOR_DATE": ad,
                "GIT_COMMITTER_NAME": cn,
                "GIT_COMMITTER_EMAIL": ce,
                "GIT_COMMITTER_DATE": cd,
            }
            replayed_sha = subprocess.check_output(
                ["git", "-C", repo, "commit-tree", new_tree, "-p", cur_parent],
                input=msg_body,
                text=True,
                env=env,
            ).strip()

        linear_chain.append({
            "module_id": mod["module_id"],
            "orig_sha": orig_sha,
            "orig_parent_sha": orig_prev,
            "replayed_sha": replayed_sha,
            "replayed_parent_sha": cur_parent,
            "tree_oid": new_tree,
        })
        cur_parent = replayed_sha
        orig_prev = orig_sha

c_sha = cur_parent
final_tree = subprocess.check_output(["git", "-C", repo, "rev-parse", f"{c_sha}^{{tree}}"], text=True).strip()

# Full candidate snapshot check relative to B0 for any residual TODO(codex) or @coupling-debt
changed = subprocess.check_output(
    ["git", "-C", repo, "-c", "core.quotepath=false", "diff", "--no-renames", "--name-only", b0_sha, c_sha],
    text=True,
).splitlines()
hits = []
for rel in changed:
    if not rel or rel.startswith("openspec/"):
        continue
    if subprocess.call(["git", "-C", repo, "cat-file", "-e", f"{c_sha}:{rel}"], stderr=subprocess.DEVNULL) != 0:
        continue
    txt = subprocess.check_output(["git", "-C", repo, "show", f"{c_sha}:{rel}"], text=True, errors="replace")
    for idx, ln in enumerate(txt.splitlines(), 1):
        if "TODO(codex)" in ln or "@coupling-debt" in ln:
            hits.append(f"{rel}:{idx}:{ln}")
if hits:
    sys.stderr.write("CANDIDATE_REJECT: 候选树相对基线 B0 存在未实现空桩 TODO(codex) 或未决 @coupling-debt:\n  " + "\n  ".join(hits) + "\n")
    sys.exit(80)

subprocess.check_call(["git", "-C", repo, "push", "--quiet", release_bare, f"{c_sha}:refs/candidates/{c_sha}"])

# If K_SHA had require-candidate-dual-judge set, automatically carry over check via K_SHA in promote
cand_dir = os.path.join(common_git, "gate-receipts", "candidates")
os.makedirs(cand_dir, exist_ok=True)
manifest_mods = [
    {
        "module_id": m["module_id"],
        "tasks_rel_path": m["tasks_rel_path"],
        "module_sha": m["module_sha"],
        "required_policy": m["required_policy"],
        "full_gate_cmd": m["full_gate_cmd"],
    }
    for m in entries
]
bbx_schema._atomic_write_json(
    os.path.join(cand_dir, f"{c_sha}.manifest.json"),
    {
        "schema_version": 3,
        "b0_sha": b0_sha,
        "k_sha": k_sha,
        "candidate_sha": c_sha,
        "tree_oid": final_tree,
        "contract_chain": contract_chain,
        "linear_chain": linear_chain,
        "modules": manifest_mods,
        "assembled_at": dt.datetime.now(dt.timezone.utc).isoformat(),
    },
)
print(c_sha)
PY
)

printf 'CANDIDATE_SHA=%s\n' "$C_SHA"
