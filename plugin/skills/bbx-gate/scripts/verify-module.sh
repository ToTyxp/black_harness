#!/usr/bin/env sh
# 可信单模块验证与出票器：从固定 K 读取策略、白名单与单测命令，自动检测升档与公共地基变更，在隔离沙箱实跑后签票
# 用法:
#   verify-module.sh <work_repo> <B0_sha> <K_sha> <module_id> <tasks_rel_path> <module_sha> [<astra_json> <carbon_json>]

set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
WORK_REPO="${1:-}"
B0_SHA="${2:-}"
K_SHA="${3:-}"
MODULE_ID="${4:-}"
TASKS_REL="${5:-}"
MODULE_SHA="${6:-}"
ASTRA_JSON="${7:-}"
CARBON_JSON="${8:-}"

is_40_hex() {
  printf '%s' "$1" | grep -Eq '^[0-9a-f]{40}$'
}

[ -d "$WORK_REPO" ] && is_40_hex "$B0_SHA" && is_40_hex "$K_SHA" && [ -n "$MODULE_ID" ] && [ -n "$TASKS_REL" ] && is_40_hex "$MODULE_SHA" || {
  echo "Usage: $0 <work_repo> <B0_sha> <K_sha> <module_id> <tasks_rel_path> <module_sha> [astra_json carbon_json]" >&2
  exit 64
}

# 1. 从 K 解析模块元数据、核验身份与 B0 匹配、并推导真实强制评审等级 (effective_policy)
META_JSON=$(python3 - "$WORK_REPO" "$B0_SHA" "$K_SHA" "$MODULE_ID" "$TASKS_REL" "$MODULE_SHA" <<'PY'
import json, os, re, subprocess, sys

repo, b0_sha, k_sha, mod_id, tasks_rel, mod_sha = sys.argv[1:7]

# Verify B0 is ancestor of K
rc = subprocess.call(["git", "-C", repo, "merge-base", "--is-ancestor", b0_sha, k_sha])
if rc != 0:
    sys.stderr.write(f"MODULE_VERIFY_REJECT: B0 ({b0_sha}) 不是 K ({k_sha}) 的祖先提交！\n")
    sys.exit(70)

try:
    raw = subprocess.check_output(["git", "-C", repo, "show", f"{k_sha}:{tasks_rel}"], text=True)
except subprocess.CalledProcessError:
    sys.stderr.write(f"MODULE_VERIFY_REJECT: 无法在 K ({k_sha}) 中读取 {tasks_rel}\n")
    sys.exit(71)

def extract_meta(label: str) -> str:
    m = re.search(rf"^-\s+\*\*{re.escape(label)}\*\*:\s*\x60?([^\x60\n]+?)\x60?\s*(?:<!--.*-->)?$", raw, re.M)
    return m.group(1).strip() if m else ""

decl_mod = extract_meta("Module ID")
decl_b0 = extract_meta("Approved Baseline (B0)")
worker_tier = extract_meta("Worker Tier")
review_policy = extract_meta("Review Policy")

if decl_mod != mod_id:
    sys.stderr.write(f"MODULE_VERIFY_REJECT: 任务包 Module ID ('{decl_mod}') 与传入 '{mod_id}' 不匹配！\n")
    sys.exit(72)
if decl_b0 != b0_sha:
    sys.stderr.write(f"MODULE_VERIFY_REJECT: 任务包登记基线 ('{decl_b0}') 与传入 B0 ('{b0_sha}') 不匹配！\n")
    sys.exit(73)
if worker_tier not in ("sol", "astra"):
    sys.stderr.write(f"MODULE_VERIFY_REJECT: 未知或缺失 Worker Tier: '{worker_tier}'\n")
    sys.exit(74)
if review_policy not in ("fast-gate", "dual-judge"):
    sys.stderr.write(f"MODULE_VERIFY_REJECT: 未知或缺失 Review Policy: '{review_policy}'\n")
    sys.exit(75)

# Extract Module Verification Gate command block
FENCE = "\x60\x60\x60"
m_cmd = re.search(
    rf"^##+\s*(?:3\.\s*)?模块自检命令.*?{FENCE}(?:bash|sh)?\n(.*?){FENCE}",
    raw,
    re.M | re.S,
)
if not m_cmd:
    m_cmd = re.search(rf"Module Verification Gate.*?{FENCE}(?:bash|sh)?\n(.*?){FENCE}", raw, re.M | re.S)
mod_test_cmd = ""
if m_cmd:
    raw_block = m_cmd.group(1).strip()
    non_comment = [ln.strip() for ln in raw_block.splitlines() if ln.strip() and not ln.strip().startswith("#")]
    if non_comment and not non_comment[0].startswith("<"):
        mod_test_cmd = raw_block
if not mod_test_cmd:
    sys.stderr.write("MODULE_VERIFY_REJECT: K 的任务包缺少有效的 Module Verification Gate 测试命令！\n")
    sys.exit(76)

effective = review_policy
reasons = [f"declared={review_policy}"]

if worker_tier == "astra":
    effective = "dual-judge"
    reasons.append("worker_tier=astra")

esc_file = os.path.join(repo, ".git", "gate-receipts", "escalations", f"{k_sha}__{mod_id}.json")
if os.path.isfile(esc_file):
    effective = "dual-judge"
    reasons.append("runtime_escalated_to_astra")

# Check shared-prelude registered implementation paths across BOTH B0 and K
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
diff_k_m = set(subprocess.check_output(["git", "-C", repo, "-c", "core.quotepath=false", "diff", "--no-renames", "--name-only", k_sha, mod_sha], text=True).splitlines())

touched_shared = sorted(shared_paths.intersection(diff_b0_k.union(diff_k_m)))
if touched_shared:
    effective = "dual-judge"
    reasons.append(f"shared_prelude_changed={','.join(touched_shared)}")

print(json.dumps({
    "effective_policy": effective,
    "reasons": reasons,
    "mod_test_cmd": mod_test_cmd,
    "worker_tier": worker_tier,
}))
PY
)

EFFECTIVE_POLICY=$(printf '%s' "$META_JSON" | python3 -c 'import json,sys; print(json.load(sys.stdin)["effective_policy"])')
MOD_TEST_CMD=$(printf '%s' "$META_JSON" | python3 -c 'import json,sys; print(json.load(sys.stdin)["mod_test_cmd"])')

# 2. 单模块独立白名单校验（若走 fast-gate 则强制开启 --fail-on-smells 硬编码零容忍）
if [ "$EFFECTIVE_POLICY" = "fast-gate" ]; then
  "$SCRIPT_DIR/audit-diff.sh" --fail-on-smells "$WORK_REPO" "$K_SHA" "$MODULE_SHA" "$TASKS_REL"
else
  "$SCRIPT_DIR/audit-diff.sh" "$WORK_REPO" "$K_SHA" "$MODULE_SHA" "$TASKS_REL"
fi

# 3. 导出模块快照并在 Default-Deny-Write Seatbelt 只读沙箱中实跑 K 规定的模块测试
MOD_RO_DIR=$(mktemp -d "${TMPDIR:-/tmp}/mod-ro-verify.XXXXXX")
cleanup() {
  if [ -d "$MOD_RO_DIR" ]; then
    chmod -R u+w "$MOD_RO_DIR" 2>/dev/null || true
    rm -rf "$MOD_RO_DIR"
  fi
}
trap cleanup EXIT INT TERM

git -C "$WORK_REPO" archive "$MODULE_SHA" | tar -x -C "$MOD_RO_DIR"
"$SCRIPT_DIR/run-readonly-check.sh" "$MOD_RO_DIR" "$MOD_TEST_CMD"

# 4. 校验双盲评委结构化 JSON（当 effective_policy == dual-judge 时强制要求两席独立 PASS）並签发防伪模块票
python3 - "$WORK_REPO" "$B0_SHA" "$K_SHA" "$MODULE_ID" "$TASKS_REL" "$MODULE_SHA" "$META_JSON" "$ASTRA_JSON" "$CARBON_JSON" <<'PY'
import datetime as dt, hashlib, json, os, sys

repo, b0_sha, k_sha, mod_id, tasks_rel, mod_sha, meta_raw, astra_p, carbon_p = sys.argv[1:10]
meta = json.loads(meta_raw)
eff = meta["effective_policy"]

judges_block = None
if eff == "dual-judge":
    if not astra_p or not carbon_p:
        sys.stderr.write(
            f"REVIEW_TIER_MISMATCH: 模块 '{mod_id}' 命中强制双审条件 ({','.join(meta['reasons'])})，必须提供 Astra 与 Carbon 两份独立评审 JSON！\n"
        )
        sys.exit(77)
    if os.path.realpath(astra_p) == os.path.realpath(carbon_p):
        sys.stderr.write("REVIEW_TIER_MISMATCH: Astra 与 Carbon 评审文件不得指向同一路径！\n")
        sys.exit(77)
    for seat, p in (("astra_xhigh", astra_p), ("carbon_high", carbon_p)):
        if not os.path.isfile(p):
            sys.stderr.write(f"REVIEW_TIER_MISMATCH: 缺少 {seat} 评审文件 {p}\n")
            sys.exit(77)
        d = json.load(open(p, encoding="utf-8"))
        if d.get("seat") != seat:
            sys.stderr.write(f"REVIEW_TIER_MISMATCH: {seat} 席位评审文件必须显式声明 \"seat\": \"{seat}\"，实际收到 {d.get('seat')!r}！\n")
            sys.exit(78)
        if d.get("module_sha") != mod_sha or d.get("verdict") != "PASS":
            sys.stderr.write(f"REVIEW_TIER_MISMATCH: {seat} 未对固定提交 {mod_sha} 给出 PASS 裁决！\n")
            sys.exit(78)
    if hashlib.sha256(open(astra_p, "rb").read()).hexdigest() == hashlib.sha256(open(carbon_p, "rb").read()).hexdigest():
        sys.stderr.write("REVIEW_TIER_MISMATCH: Astra 与 Carbon 评审文件内容完全雷同（疑似复制单份报告），拒绝签票！\n")
        sys.exit(78)
    judges_block = {
        "astra_xhigh": json.load(open(astra_p, encoding="utf-8")).get("summary", ""),
        "carbon_high": json.load(open(carbon_p, encoding="utf-8")).get("summary", ""),
    }

out_dir = os.path.join(os.path.realpath(repo), ".git", "gate-receipts", "reviews")
os.makedirs(out_dir, exist_ok=True)
out_path = os.path.join(out_dir, f"{mod_sha}.json")
payload = {
    "schema_version": 2,
    "module_id": mod_id,
    "tasks_rel_path": tasks_rel,
    "b0_sha": b0_sha,
    "k_sha": k_sha,
    "module_sha": mod_sha,
    "effective_policy": eff,
    "policy_reasons": meta["reasons"],
    "verdict": "PASS",
    "judges": judges_block,
    "verified_at": dt.datetime.now(dt.timezone.utc).isoformat(),
}
with open(out_path, "w", encoding="utf-8") as f:
    json.dump(payload, f, ensure_ascii=False, indent=2)
print(out_path)
PY
