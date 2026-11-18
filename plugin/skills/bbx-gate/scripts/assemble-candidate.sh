#!/usr/bin/env sh
# 一次性组装并固定唯一候选提交 C_SHA（逐模块核验绑定身份、单模块白名单、有效策略与 B0 基线一致性）
# 用法:
#   assemble-candidate.sh <work_repo> <release_bare_repo> <B0_sha> <K_sha> <mod_id:tasks_rel:mod_sha> [...]

set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
WORK_REPO="${1:-}"
RELEASE_BARE="${2:-}"
B0_SHA="${3:-}"
K_SHA="${4:-}"

[ "$#" -ge 5 ] || {
  echo "Usage: $0 <work_repo> <release_bare_repo> <B0_sha> <K_sha> <mod_id:tasks_rel:mod_sha> [...]" >&2
  exit 64
}
shift 4
SPECS="$*"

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

git -C "$WORK_REPO" merge-base --is-ancestor "$B0_SHA" "$K_SHA" || {
  echo "STALE_CONTRACT_BASE: B0 ($B0_SHA) 不是 K ($K_SHA) 的祖先提交！" >&2
  exit 71
}

# 1. 逐模块核验绑定关系 (mod_id, tasks_rel, b0_sha, k_sha, mod_sha)、防重、单模块白名单及升级要求
PARSED_MODULES=$(python3 - "$WORK_REPO" "$B0_SHA" "$K_SHA" "$SCRIPT_DIR/audit-diff.sh" $SPECS <<'PY'
import json, os, re, subprocess, sys

repo, b0_sha, k_sha, audit_sh = sys.argv[1:5]
specs = sys.argv[5:]

seen_mods = set()
seen_tasks = set()
entries = []

# Shared prelude paths across BOTH B0 and K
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

for sp in specs:
    parts = sp.split(":")
    if len(parts) != 3:
        sys.stderr.write(f"CANDIDATE_REJECT: 模块参数必须为 'module_id:tasks_rel:module_sha'，收到 '{sp}'\n")
        sys.exit(71)
    mod_id, tasks_rel, mod_sha = parts
    if not re.match(r"^[0-9a-f]{40}$", mod_sha):
        sys.stderr.write(f"CANDIDATE_REJECT: 拒绝非 40 位固定 SHA: '{mod_sha}'\n")
        sys.exit(71)
    if mod_id in seen_mods or tasks_rel in seen_tasks:
        sys.stderr.write(f"CANDIDATE_REJECT: 检测到重复的 module_id 或 tasks_rel: '{sp}'\n")
        sys.exit(72)
    seen_mods.add(mod_id)
    seen_tasks.add(tasks_rel)

    if subprocess.call(["git", "-C", repo, "merge-base", "--is-ancestor", k_sha, mod_sha]) != 0:
        sys.stderr.write(f"CANDIDATE_REJECT: K ({k_sha}) 不是模块提交 '{mod_id}' ({mod_sha}) 的祖先！\n")
        sys.exit(71)

    raw = subprocess.check_output(["git", "-C", repo, "show", f"{k_sha}:{tasks_rel}"], text=True)
    def meta(label: str) -> str:
        m = re.search(rf"^-\s+\*\*{re.escape(label)}\*\*:\s*\x60?([^\x60\n]+?)\x60?\s*(?:<!--.*-->)?$", raw, re.M)
        return m.group(1).strip() if m else ""

    decl_mod = meta("Module ID")
    decl_b0 = meta("Approved Baseline (B0)")
    w_tier = meta("Worker Tier")
    r_pol = meta("Review Policy")

    if decl_b0 != b0_sha:
        sys.stderr.write(
            f"STALE_CONTRACT_BASE: 模块 '{mod_id}' 在 K 中登记的基线为 '{decl_b0}'，与当前发布基线 '{b0_sha}' 不一致（禁止用新基线配旧 K 抹掉热修）！\n"
        )
        sys.exit(73)
    if decl_mod != mod_id or w_tier not in ("sol", "astra") or r_pol not in ("fast-gate", "dual-judge"):
        sys.stderr.write(f"CANDIDATE_REJECT: 模块 '{mod_id}' 任务包元数据不匹配或策略非法！\n")
        sys.exit(74)

    # Extract Full Candidate Gate command
    FENCE = "\x60\x60\x60"
    m_full = re.search(rf"Full Candidate Gate.*?{FENCE}(?:bash|sh)?\n(.*?){FENCE}", raw, re.M | re.S)
    if not m_full:
        m_full = re.search(rf"^##+\s*(?:4\.\s*)?完整候选门禁命令.*?{FENCE}(?:bash|sh)?\n(.*?){FENCE}", raw, re.M | re.S)
    full_cmd = ""
    if m_full:
        raw_block = m_full.group(1).strip()
        non_comment = [ln.strip() for ln in raw_block.splitlines() if ln.strip() and not ln.strip().startswith("#")]
        if non_comment and not non_comment[0].startswith("<"):
            full_cmd = raw_block
    if not full_cmd:
        sys.stderr.write(f"CANDIDATE_REJECT: 模块 '{mod_id}' 在 K 中未定义有效的 Full Candidate Gate 命令！\n")
        sys.exit(75)

    # Compute required policy
    req_pol = "dual-judge" if (r_pol == "dual-judge" or w_tier == "astra") else "fast-gate"
    if os.path.isfile(os.path.join(repo, ".git", "gate-receipts", "escalations", f"{k_sha}__{mod_id}.json")):
        req_pol = "dual-judge"
    diff_k_m = set(subprocess.check_output(["git", "-C", repo, "-c", "core.quotepath=false", "diff", "--no-renames", "--name-only", k_sha, mod_sha], text=True).splitlines())
    if shared_paths.intersection(diff_b0_k.union(diff_k_m)):
        req_pol = "dual-judge"

    # Per-module isolated scope audit (NOT union! Avoid unread PIPE deadlock via DEVNULL)
    audit_cmd = [audit_sh] + (["--fail-on-smells"] if req_pol == "fast-gate" else []) + [repo, k_sha, mod_sha, tasks_rel]
    if subprocess.run(audit_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode != 0:
        sys.stderr.write(f"CANDIDATE_REJECT: 模块 '{mod_id}' ({mod_sha}) 未通过单模块独立白名单或硬编码审计！\n")
        sys.exit(76)

    # Verify module receipt
    rp = os.path.join(repo, ".git", "gate-receipts", "reviews", f"{mod_sha}.json")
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
        "required_policy": req_pol,
        "full_gate_cmd": full_cmd,
    })

print(json.dumps(entries))
PY
)

TMP_ASSEMBLE=$(mktemp -d "${TMPDIR:-/tmp}/cand-assemble.XXXXXX")
cleanup() {
  if [ -d "$TMP_ASSEMBLE" ]; then
    git -C "$WORK_REPO" worktree remove --force "$TMP_ASSEMBLE" 2>/dev/null || rm -rf "$TMP_ASSEMBLE"
  fi
}
trap cleanup EXIT INT TERM

git -C "$WORK_REPO" worktree add --quiet --detach "$TMP_ASSEMBLE" "$K_SHA"
MOD_SHAS=$(printf '%s' "$PARSED_MODULES" | python3 -c 'import json,sys; print(" ".join(x["module_sha"] for x in json.load(sys.stdin)))')
for msha in $MOD_SHAS; do
  git -C "$TMP_ASSEMBLE" merge --no-gpg-sign --quiet --no-ff -m "assemble module $msha" "$msha"
done

FINAL_TREE=$(git -C "$TMP_ASSEMBLE" rev-parse "HEAD^{tree}")
C_SHA=$(git -C "$WORK_REPO" commit-tree "$FINAL_TREE" -p "$B0_SHA" -m "release: candidate from K=$K_SHA (modules: $MOD_SHAS)")

# 全候选树防漏模块/防残留债务扫描 (阻断 K 中未实现模块的 TODO(codex) 或 B0->K 探索债务进入 C_SHA)
python3 - "$WORK_REPO" "$B0_SHA" "$C_SHA" <<'PY'
import subprocess, sys

repo, b0_sha, c_sha = sys.argv[1:4]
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
PY

git -C "$WORK_REPO" push --quiet "$RELEASE_BARE" "$C_SHA:refs/candidates/$C_SHA"

mkdir -p "$WORK_REPO/.git/gate-receipts/candidates"
python3 - "$WORK_REPO/.git/gate-receipts/candidates/${C_SHA}.manifest.json" "$B0_SHA" "$K_SHA" "$C_SHA" "$FINAL_TREE" "$PARSED_MODULES" <<'PY'
import datetime as dt, json, sys
out, b0, k, c, tree, mods_raw = sys.argv[1:7]
with open(out, "w", encoding="utf-8") as f:
    json.dump({
        "b0_sha": b0,
        "k_sha": k,
        "candidate_sha": c,
        "tree_oid": tree,
        "modules": json.loads(mods_raw),
        "assembled_at": dt.datetime.now(dt.timezone.utc).isoformat(),
    }, f, indent=2)
PY

printf 'CANDIDATE_SHA=%s\n' "$C_SHA"
