#!/usr/bin/env sh
# 组装并只读验证不可变合并候选提交 C（仅接受经只读评委签票的固定模块 Commit SHA，绝不接受分支名）
# 用法:
#   prepare-candidate.sh <work_repo> <release_bare_repo> <B0_sha> <K_sha> <tasks_paths_csv> <full_test_cmd> <module_sha_1> [<module_sha_2> ...]

set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
WORK_REPO="${1:-}"
RELEASE_BARE="${2:-}"
B0_SHA="${3:-}"
K_SHA="${4:-}"
TASKS_CSV="${5:-}"
FULL_TEST_CMD="${6:-}"

[ "$#" -ge 7 ] || {
  echo "Usage: $0 <work_repo> <release_bare_repo> <B0_sha> <K_sha> <tasks_csv> <full_test_cmd> <module_sha_1> [...]" >&2
  exit 64
}
shift 6
MODULE_SHAS="$*"

is_40_hex() {
  printf '%s' "$1" | grep -Eq '^[0-9a-f]{40}$'
}

is_40_hex "$B0_SHA" || { echo "Error: B0_sha 必须是 40 位固定 Commit SHA" >&2; exit 64; }
is_40_hex "$K_SHA" || { echo "Error: K_sha 必须是 40 位固定 Commit SHA" >&2; exit 64; }

CUR_RELEASE_MAIN=$(git --git-dir="$RELEASE_BARE" rev-parse --verify refs/heads/main)
if [ "$CUR_RELEASE_MAIN" != "$B0_SHA" ]; then
  echo "CANDIDATE_REJECT: 裸发布库当前 main ($CUR_RELEASE_MAIN) 已不等于预期 B0 ($B0_SHA)" >&2
  exit 70
fi

# 1. 校验每个纳入组装的模块提交均为 40 位固定 SHA 且持有匹配的 PASS 评审票据
for msha in $MODULE_SHAS; do
  is_40_hex "$msha" || {
    echo "CANDIDATE_REJECT: 拒绝使用分支名或非完整 SHA [$msha] 组装候选！" >&2
    exit 71
  }
  REV_RECEIPT="$WORK_REPO/.git/gate-receipts/reviews/${msha}.json"
  if [ ! -f "$REV_RECEIPT" ]; then
    echo "CANDIDATE_REJECT: 模块提交 [$msha] 缺少只读评委签票 ($REV_RECEIPT)" >&2
    exit 72
  fi
  python3 - "$REV_RECEIPT" "$msha" "$K_SHA" <<'PY'
import json, sys
p, exp_m, exp_k = sys.argv[1], sys.argv[2], sys.argv[3]
data = json.load(open(p, encoding="utf-8"))
if data.get("module_sha") != exp_m or data.get("k_sha") != exp_k or data.get("verdict") != "PASS":
    sys.exit(1)
PY
done

TMP_ASSEMBLE=$(mktemp -d "${TMPDIR:-/tmp}/cand-assemble.XXXXXX")
CAND_RO_DIR=$(mktemp -d "${TMPDIR:-/tmp}/cand-readonly-tree.XXXXXX")
cleanup() {
  if [ -d "$TMP_ASSEMBLE" ]; then
    git -C "$WORK_REPO" worktree remove --force "$TMP_ASSEMBLE" 2>/dev/null || rm -rf "$TMP_ASSEMBLE"
  fi
  if [ -d "$CAND_RO_DIR" ]; then
    chmod -R u+w "$CAND_RO_DIR" 2>/dev/null || true
    rm -rf "$CAND_RO_DIR"
  fi
}
trap cleanup EXIT INT TERM

# 2. 从固定契约起点 K 合并所有已签票模块固定 SHA，生成以 B0 为父提交的不可变提交 C
git -C "$WORK_REPO" worktree add --quiet --detach "$TMP_ASSEMBLE" "$K_SHA"
for msha in $MODULE_SHAS; do
  git -C "$TMP_ASSEMBLE" merge --quiet --no-ff -m "assemble module $msha" "$msha"
done

FINAL_TREE=$(git -C "$TMP_ASSEMBLE" rev-parse "HEAD^{tree}")
C_SHA=$(git -C "$WORK_REPO" commit-tree "$FINAL_TREE" -p "$B0_SHA" -m "release: verified candidate from K=$K_SHA (modules: $MODULE_SHAS)")

# 3. 校验 C 相对 K 仅修改 Allowed Files，无残留桩或 @coupling-debt（尺子取自 K）
"$SCRIPT_DIR/audit-diff.sh" "$WORK_REPO" "$K_SHA" "$C_SHA" "$TASKS_CSV"

# 4. 导出纯静态只读候选源码与测试树（无 .git 目录），在只读挂载下执行全量门禁
git -C "$WORK_REPO" archive "$C_SHA" | tar -x -C "$CAND_RO_DIR"
"$SCRIPT_DIR/run-readonly-check.sh" "$CAND_RO_DIR" "$FULL_TEST_CMD"

# 5. 将不可变候选提交对象同步至专用裸发布库的候选命名空间（绝不移动 refs/heads/main）
git -C "$WORK_REPO" push --quiet "$RELEASE_BARE" "$C_SHA:refs/candidates/$C_SHA"

# 6. 签发绑定 B0 / K / 模块固定 SHA / C 的测试通过票据
mkdir -p "$WORK_REPO/.git/gate-receipts/candidates"
python3 - "$WORK_REPO/.git/gate-receipts/candidates/${C_SHA}.test.json" "$B0_SHA" "$K_SHA" "$C_SHA" "$FINAL_TREE" "$MODULE_SHAS" <<'PY'
import datetime as dt, json, sys
out, b0, k, c, tree, mods = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4], sys.argv[5], sys.argv[6].split()
payload = {
    "b0_sha": b0,
    "k_sha": k,
    "candidate_sha": c,
    "tree_oid": tree,
    "module_shas": mods,
    "status": "PASS",
    "verified_at": dt.datetime.now(dt.timezone.utc).isoformat(),
}
with open(out, "w", encoding="utf-8") as f:
    json.dump(payload, f, indent=2)
PY

printf 'CANDIDATE_SHA=%s\n' "$C_SHA"
