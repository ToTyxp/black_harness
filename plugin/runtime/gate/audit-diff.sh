#!/usr/bin/env sh
# V7.0 Deny-Overrides (Protected > Allowed) + Per-Commit Single-Parent Explicit Tree Diff Auditor
# 用法: audit-diff.sh [--fail-on-smells] <repo_dir> <K_sha> <target_sha> <tasks_paths_csv>

set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
SCHEMA_PY=$(CDPATH= cd -- "$SCRIPT_DIR/../.." && pwd)/scripts/bbx_schema.py

FAIL_ON_SMELLS=0
if [ "${1:-}" = "--fail-on-smells" ]; then
  FAIL_ON_SMELLS=1
  shift
fi

REPO_DIR="${1:-}"
K_SHA="${2:-}"
TARGET_SHA="${3:-}"
TASKS_CSV="${4:-}"

is_40_hex() {
  printf '%s' "$1" | grep -Eq '^[0-9a-f]{40}$'
}

[ -d "$REPO_DIR" ] && is_40_hex "$K_SHA" && is_40_hex "$TARGET_SHA" && [ -n "$TASKS_CSV" ] || {
  echo "Usage: $0 [--fail-on-smells] <repo_dir> <40-char-K-sha> <40-char-target-sha> <tasks_paths_csv>" >&2
  exit 64
}

exec python3 -B - "$REPO_DIR" "$K_SHA" "$TARGET_SHA" "$TASKS_CSV" "$FAIL_ON_SMELLS" "$SCHEMA_PY" <<'PY'
import importlib.util, subprocess, sys

repo, k_sha, target_sha, csv_paths, fail_smells_str, schema_py = sys.argv[1:7]
fail_smells = fail_smells_str == "1"

spec = importlib.util.spec_from_file_location("bbx_schema", schema_py)
bbx_schema = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bbx_schema)

allowed = []
protected = []
for rel in [p.strip() for p in csv_paths.split(",") if p.strip()]:
    try:
        raw = subprocess.check_output(["git", "-C", repo, "show", f"{k_sha}:{rel}"], text=True)
    except subprocess.CalledProcessError:
        sys.stderr.write(f"AUDIT_FAIL: 无法从固定契约提交 K ({k_sha}) 读取 {rel}\n")
        sys.exit(65)
    pkt = bbx_schema.parse_tasks_packet(raw)
    allowed.extend(pkt["allowed_scope"])
    protected.extend(pkt["protected_contracts"])

if not allowed:
    sys.stderr.write(f"AUDIT_FAIL: 无法从固定契约提交 K ({k_sha}) 提取有效的 Allowed Scope 白名单\n")
    sys.exit(65)

try:
    res = bbx_schema.audit_commit_chain(
        repo,
        k_sha,
        target_sha,
        allowed,
        protected,
        fail_on_smells=fail_smells,
    )
except bbx_schema.SchemaError as exc:
    sys.stderr.write(f"AUDIT_FAIL: [{exc.code}] {exc.message}\n")
    sys.exit(exc.exit_code)

print(f"=== [1/3] 逐提交单父链与 Protected>Allowed 边界校验 (K={k_sha[:10]} -> Target={target_sha[:10]}, commits={len(res['commits'])}) ===")
for p in res["touched_paths"]:
    print(f"  路径: {p}")

if not res["ok"]:
    for v in res["violations"]:
        sys.stderr.write(f"❌ 审计阻断: {v}\n")
    sys.exit(1)

print("✅ 全部中间与末端提交均满足 Protected>Allowed 围栏，且无残留 TODO(codex) / @coupling-debt")
if res["smell_warnings"]:
    print("⚠️ 发现疑似硬编码或兼容垫片信号（需双盲评审复核）：")
    for w in res["smell_warnings"]:
        print(f"  {w}")
else:
    print("✅ 硬编码与垫片告警数 = 0")
PY
