#!/usr/bin/env sh
# V4 门禁基础设施自动化正反验收脚本（在隔离临时演练仓与专用裸发布库中实测，零触碰真实仓 main）
set -eu

REPO_ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/../../../.." && pwd)
WORKTREE_SH="$REPO_ROOT/.agents/skills/codex-dispatch/scripts/worktree.sh"
BRIDGE_SH="$REPO_ROOT/.agents/skills/codex-dispatch/scripts/codex-bridge.sh"
RO_CHECK_SH="$REPO_ROOT/.agents/skills/diff-dedup-review/scripts/run-readonly-check.sh"
RECORD_PY="$REPO_ROOT/.agents/skills/diff-dedup-review/scripts/record-receipt.py"
PREPARE_SH="$REPO_ROOT/.agents/skills/diff-dedup-review/scripts/prepare-candidate.sh"
PROMOTE_SH="$REPO_ROOT/.agents/skills/diff-dedup-review/scripts/promote-candidate.sh"
GUARD_PY="$REPO_ROOT/.agents/scripts/subagent-guard.py"

SANDBOX_BASE=$(mktemp -d "${TMPDIR:-/tmp}/v4-gate-selftest.XXXXXX")
RELEASE_BARE="$SANDBOX_BASE/release.git"
WORK_REPO="$SANDBOX_BASE/work"
USER_CHECKOUT="$SANDBOX_BASE/user-checkout"

cleanup() {
  chmod -R u+w "$SANDBOX_BASE" 2>/dev/null || true
  rm -rf "$SANDBOX_BASE"
}
trap cleanup EXIT INT TERM

fail() {
  echo "❌ SELFTEST_FAIL: $1" >&2
  exit 1
}

pass() {
  echo "✅ SELFTEST_PASS: $1"
}

echo "=== [Test 1/5] 非 /tmp 路径硬拦截校验 ==="
mkdir -p "$SANDBOX_BASE/fake-tmp-wt"
printf 'noop\n' > "$SANDBOX_BASE/prompt.txt"
set +e
"$BRIDGE_SH" run-worker sol "$SANDBOX_BASE/fake-tmp-wt" "$SANDBOX_BASE/prompt.txt" 2>"$SANDBOX_BASE/err1.txt"
RC=$?
set -e
[ "$RC" -eq 91 ] || fail "预期 /tmp 工作树被返回码 91 拦截，实际返回 $RC"
pass "codex-bridge.sh 硬拒绝位于 /tmp 下的工作树 (exit 91)"

echo "=== [Test 2/5] 构建专用裸发布库 B0 与契约分支 K 分离拓扑 ==="
git init --bare --quiet -b main "$RELEASE_BARE"
git clone --quiet "$RELEASE_BARE" "$WORK_REPO"
git -C "$WORK_REPO" config user.email "gate@example.com"
git -C "$WORK_REPO" config user.name "Gate Tester"

mkdir -p "$WORK_REPO/pkg" "$WORK_REPO/tests"
cat > "$WORK_REPO/pkg/__init__.py" <<'EOF'
EOF
cat > "$WORK_REPO/pkg/base.py" <<'EOF'
def base_ok() -> bool:
    return True
EOF
cat > "$WORK_REPO/tests/test_base.py" <<'EOF'
import unittest
from pkg.base import base_ok

class TestBase(unittest.TestCase):
    def test_ok(self):
        self.assertTrue(base_ok())
EOF
git -C "$WORK_REPO" add .
git -C "$WORK_REPO" commit --quiet -m "chore: green baseline B0"
git -C "$WORK_REPO" push --quiet origin main
B0_SHA=$(git --git-dir="$RELEASE_BARE" rev-parse refs/heads/main)

# 模拟用户独立检出工作区并留有未提交本地文件（用于验证发布器绝不覆盖用户工作区）
git clone --quiet "$RELEASE_BARE" "$USER_CHECKOUT"
printf 'precious-local-edit\n' > "$USER_CHECKOUT/pkg/base.py"

# 切出契约分支 K（含空桩与红灯测试，B0 保持不变）
git -C "$WORK_REPO" checkout --quiet -b contract/demo "$B0_SHA"
mkdir -p "$WORK_REPO/openspec/changes/mod-a"
cat > "$WORK_REPO/openspec/changes/mod-a/tasks.md" <<'EOF'
# Task mod-a
### Allowed Files
- `pkg/mod_a.py`
### Protected Files
- `tests/test_mod_a.py`
EOF
cat > "$WORK_REPO/pkg/mod_a.py" <<'EOF'
def compute(x: int) -> int:
    raise NotImplementedError("TODO(codex)")
EOF
cat > "$WORK_REPO/tests/test_mod_a.py" <<'EOF'
import unittest
from pkg.mod_a import compute

class TestModA(unittest.TestCase):
    def test_compute(self):
        self.assertEqual(compute(3), 6)
EOF
git -C "$WORK_REPO" add .
git -C "$WORK_REPO" commit --quiet -m "spec: contract start K"
K_SHA=$(git -C "$WORK_REPO" rev-parse HEAD)
[ "$(git --git-dir="$RELEASE_BARE" rev-parse refs/heads/main)" = "$B0_SHA" ] || fail "K 提交不应污染裸发布库 main"
pass "绿色基线 B0 与红测契约分支 K 彻底分离"

echo "=== [Test 3/5] 只读候选树防写污染正反实测 ==="
RO_SAMPLE="$SANDBOX_BASE/ro-sample"
mkdir -p "$RO_SAMPLE"
git -C "$WORK_REPO" archive "$B0_SHA" | tar -x -C "$RO_SAMPLE"
"$RO_CHECK_SH" "$RO_SAMPLE" "python3 -m unittest discover -s tests"
set +e
"$RO_CHECK_SH" "$RO_SAMPLE" "python3 -c 'open(\"pkg/polluted.txt\", \"w\").write(\"bad\")'" 2>/dev/null
RC_WRITE=$?
set -e
[ "$RC_WRITE" -ne 0 ] || fail "向只读候选源码目录写文件应当场报错失败！"
[ ! -e "$RO_SAMPLE/pkg/polluted.txt" ] || fail "只读候选源码目录不应出现被写入的文件！"
pass "只读候选树正常测试全绿，尝试写候选源码目录当场报错拒绝"

echo "=== [Test 4/5] 篡改尺子拦截 + 固定 SHA 票据失效 + 缺人工票阻断实测 ==="
# 4a: 篡改受保护测试文件的分支必须被拒
git -C "$WORK_REPO" checkout --quiet -b work/bad "$K_SHA"
printf 'def compute(x: int) -> int:\n    return x * 2\n' > "$WORK_REPO/pkg/mod_a.py"
printf '# tampered\n' >> "$WORK_REPO/tests/test_mod_a.py"
git -C "$WORK_REPO" commit --quiet -am "bad: tampered protected test"
BAD_SHA=$(git -C "$WORK_REPO" rev-parse HEAD)
python3 "$RECORD_PY" review --repo "$WORK_REPO" --module-id mod-a --k-sha "$K_SHA" --module-sha "$BAD_SHA" --verdict PASS --astra-summary ok --carbon-summary ok >/dev/null
set +e
"$PREPARE_SH" "$WORK_REPO" "$RELEASE_BARE" "$B0_SHA" "$K_SHA" "openspec/changes/mod-a/tasks.md" "python3 -m unittest discover -s tests" "$BAD_SHA" >/dev/null 2>&1
RC_BAD=$?
set -e
[ "$RC_BAD" -ne 0 ] || fail "篡改受保护测试文件的提交必须被 prepare-candidate.sh 拒绝"

# 4b: 合规实现 M_SHA1 签票后，若模块又提交 M_SHA2 而未重新评审，M_SHA2 必须因无匹配票据被拒
git -C "$WORK_REPO" checkout --quiet -b work/good "$K_SHA"
printf 'def compute(x: int) -> int:\n    return x * 2\n' > "$WORK_REPO/pkg/mod_a.py"
git -C "$WORK_REPO" commit --quiet -am "feat: clean mod_a v1"
M_SHA1=$(git -C "$WORK_REPO" rev-parse HEAD)
python3 "$RECORD_PY" review --repo "$WORK_REPO" --module-id mod-a --k-sha "$K_SHA" --module-sha "$M_SHA1" --verdict PASS --astra-summary ok --carbon-summary ok >/dev/null

printf 'def compute(x: int) -> int:\n    return x + x\n' > "$WORK_REPO/pkg/mod_a.py"
git -C "$WORK_REPO" commit --quiet -am "feat: unreviewed mod_a v2"
M_SHA2=$(git -C "$WORK_REPO" rev-parse HEAD)
set +e
"$PREPARE_SH" "$WORK_REPO" "$RELEASE_BARE" "$B0_SHA" "$K_SHA" "openspec/changes/mod-a/tasks.md" "python3 -m unittest discover -s tests" "$M_SHA2" >/dev/null 2>&1
RC_UNREV=$?
set -e
[ "$RC_UNREV" -ne 0 ] || fail "模块提交变化产生新 SHA 后，旧评审票不可沿用！"

# 用已签票的固定 M_SHA1 组装候选 C
CAND_OUT=$("$PREPARE_SH" "$WORK_REPO" "$RELEASE_BARE" "$B0_SHA" "$K_SHA" "openspec/changes/mod-a/tasks.md" "python3 -m unittest discover -s tests" "$M_SHA1")
C_SHA=$(printf '%s\n' "$CAND_OUT" | tail -n 1 | cut -d= -f2)

# 4c: 未签发同一 C 的人工确认票据时，promote-candidate.sh 必须拒绝推进
set +e
"$PROMOTE_SH" "$WORK_REPO" "$RELEASE_BARE" "$C_SHA" "$B0_SHA" >/dev/null 2>&1
RC_NO_HUMAN=$?
set -e
[ "$RC_NO_HUMAN" -ne 0 ] || fail "缺少人工确认票据时绝不允许仅有测试绿票就推进 main！"
pass "篡改尺子拦截、固定模块 SHA 签票绑定、推进前人工确认票据硬约束全部通过"

echo "=== [Test 5/5] 专用裸发布库 CAS 竞态阻断与零工作区触碰实测 ==="
python3 "$RECORD_PY" human --repo "$WORK_REPO" --candidate-sha "$C_SHA" --b0-sha "$B0_SHA" --approved true --note "verified sample output" >/dev/null

# 模拟并发场景：另一提交 B1 先推进了 release.git 的 main
git -C "$WORK_REPO" checkout --quiet -b hotfix "$B0_SHA"
printf '# hotfix\n' >> "$WORK_REPO/pkg/base.py"
git -C "$WORK_REPO" commit --quiet -am "hotfix: advance main to B1"
B1_SHA=$(git -C "$WORK_REPO" rev-parse HEAD)
git -C "$WORK_REPO" push --quiet "$RELEASE_BARE" "$B1_SHA:refs/heads/main"

# 此时再拿基于 B0 的已验候选 C 推进，必须原子失败！
set +e
"$PROMOTE_SH" "$WORK_REPO" "$RELEASE_BARE" "$C_SHA" "$B0_SHA" >/dev/null 2>&1
RC_RACE=$?
set -e
[ "$RC_RACE" -ne 0 ] || fail "当裸发布库 main 已前进到 B1 时，基于旧 B0 的候选 C 必须被原子拒绝！"
[ "$(git --git-dir="$RELEASE_BARE" rev-parse refs/heads/main)" = "$B1_SHA" ] || fail "被拒后裸发布库 main 必须保持 B1 不变！"

# 将裸发布库重置回 B0 测试正常集齐三票推进成功，且用户工作区本地编辑毫发无损
git --git-dir="$RELEASE_BARE" update-ref refs/heads/main "$B0_SHA" "$B1_SHA"
"$PROMOTE_SH" "$WORK_REPO" "$RELEASE_BARE" "$C_SHA" "$B0_SHA" >/dev/null
[ "$(git --git-dir="$RELEASE_BARE" rev-parse refs/heads/main)" = "$C_SHA" ] || fail "三票齐全且基线匹配时应成功推进至 C_SHA"
[ "$(cat "$USER_CHECKOUT/pkg/base.py")" = "precious-local-edit" ] || fail "发布器严禁触碰或覆盖用户检出工作区文件！"
pass "裸发布库纯引用原子 CAS 竞态拒绝与用户工作区零耦合实测通过"

echo "🎉 ALL 5 INFRASTRUCTURE GATE SUITES PASSED!"
