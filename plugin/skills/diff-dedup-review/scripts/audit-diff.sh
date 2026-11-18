#!/usr/bin/env sh
# 可信尺子边界与反冗余审计脚本：始终从固定契约提交 K 读取白名单，支持 --fail-on-smells 阻断硬编码快票
# 用法: audit-diff.sh [--fail-on-smells] <repo_dir> <K_sha> <target_sha> <tasks_paths_csv>

set -eu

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

ALLOWED_LIST=$(python3 - "$REPO_DIR" "$K_SHA" "$TASKS_CSV" <<'PY'
import subprocess, sys

repo, k_sha, csv_paths = sys.argv[1], sys.argv[2], sys.argv[3]
allowed = set()
for rel in [p.strip() for p in csv_paths.split(",") if p.strip()]:
    raw = subprocess.check_output(["git", "-C", repo, "show", f"{k_sha}:{rel}"], text=True)
    in_sec = False
    for line in raw.splitlines():
        if line.startswith("### Allowed Files"):
            in_sec = True
            continue
        if line.startswith("### ") or line.startswith("## "):
            in_sec = False
        if in_sec and line.lstrip().startswith("- "):
            item = line.lstrip()[2:].strip().strip("\x60").strip()
            if item and not item.startswith("<"):
                allowed.add(item)
if not allowed:
    sys.exit(2)
for a in sorted(allowed):
    print(a)
PY
) || {
  echo "AUDIT_FAIL: 无法从固定契约提交 K ($K_SHA) 提取有效的 Allowed Files 白名单" >&2
  exit 65
}

CHANGED_FILES=$(git -C "$REPO_DIR" diff --name-only "$K_SHA" "$TARGET_SHA")
if [ -z "$CHANGED_FILES" ]; then
  echo "AUDIT_FAIL: 提交 ($TARGET_SHA) 相对契约提交 K ($K_SHA) 没有任何变更" >&2
  exit 66
fi

VIOLATION=0
echo "=== [1/3] 白名单与受保护契约零篡改校验 (K=$K_SHA -> Target=$TARGET_SHA) ==="
for f in $CHANGED_FILES; do
  MATCH=0
  for a in $ALLOWED_LIST; do
    if [ "$f" = "$a" ]; then
      MATCH=1
      break
    fi
  done
  if [ "$MATCH" -eq 0 ]; then
    echo "❌ 越界篡改阻断: [$f] 不在 K 批准的对应 Allowed Files 白名单内！" >&2
    VIOLATION=1
  else
    echo "✅ 合规变更: $f"
  fi
done

echo "=== [2/3] 未完成空桩与未决耦合债务阻断检查 ==="
ADDED_LINES=$(git -C "$REPO_DIR" diff -U0 "$K_SHA" "$TARGET_SHA" | grep -E '^\+[^+]' || true)
if printf '%s\n' "$ADDED_LINES" | grep -Eq 'TODO\(codex\)'; then
  echo "❌ 阻断: 仍存在未实现的 TODO(codex) 空桩标记" >&2
  VIOLATION=1
else
  echo "✅ 无残留 TODO(codex)"
fi

if printf '%s\n' "$ADDED_LINES" | grep -Eq '@coupling-debt'; then
  echo "❌ 阻断: 存在未决假设 @coupling-debt，严禁进入发布候选！" >&2
  VIOLATION=1
else
  echo "✅ 无残留 @coupling-debt"
fi

echo "=== [3/3] 硬编码与冗余坏味道机械扫描 ==="
HARDCODE_HITS=$(printf '%s\n' "$ADDED_LINES" | grep -En '(/Users/|/home/|localhost:[0-9]+|127\.0\.0\.1:[0-9]+|_old\b|_v2\b|Deprecated|debugger)' || true)
if [ -n "$HARDCODE_HITS" ]; then
  if [ "$FAIL_ON_SMELLS" -eq 1 ]; then
    echo "❌ 快通道硬编码零容忍阻断 (--fail-on-smells)：" >&2
    printf '%s\n' "$HARDCODE_HITS" >&2
    VIOLATION=1
  else
    echo "⚠️ 发现疑似路径/端口硬编码或兼容垫片信号（需双盲评审复核）："
    printf '%s\n' "$HARDCODE_HITS"
  fi
else
  echo "✅ 硬编码与垫片告警数 = 0"
fi

exit "$VIOLATION"
