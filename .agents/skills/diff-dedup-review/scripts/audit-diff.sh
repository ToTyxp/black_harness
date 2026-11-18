#!/usr/bin/env sh
# 零 Token 机械预审门禁脚本：检查文件越界篡改、代码膨胀比与常见 GPT 冗余坏味道
# 用法: ./audit-diff.sh <base-ref> <target-ref> [tasks-md-path]
# 示例: ./audit-diff.sh main codex/user-auth openspec/changes/user-auth/tasks.md

set -eu

BASE_REF="${1:-main}"
TARGET_REF="${2:-HEAD}"
TASKS_FILE="${3:-}"

echo "=== [1/4] 变更统计 ($BASE_REF...$TARGET_REF) ==="
git diff --stat "$BASE_REF...$TARGET_REF"

CHANGED_FILES=$(git diff --name-only "$BASE_REF...$TARGET_REF")
if [ -z "$CHANGED_FILES" ]; then
  echo "警告: 未检测到任何提交差异（若更改尚未 commit，请在对应 worktree 中先 git commit）。"
  exit 0
fi

echo ""
echo "=== [2/4] 黑箱写入白名单校验 (Scope Guard) ==="
VIOLATION=0
if [ -n "$TASKS_FILE" ] && [ -f "$TASKS_FILE" ]; then
  ALLOWED_LIST=$(awk '
    /^### Allowed Files/ { in_allowed=1; next }
    /^### / || /^## / { in_allowed=0 }
    in_allowed && /^- / {
      gsub(/\140/, "");
      sub(/^- +/, "");
      sub(/ +$/, "");
      if (length($0) > 0 && $0 !~ /^</) print $0
    }
  ' "$TASKS_FILE")

  for f in $CHANGED_FILES; do
    MATCHED=0
    for allowed in $ALLOWED_LIST; do
      if [ "$f" = "$allowed" ]; then
        MATCHED=1
        break
      fi
    done
    if [ "$MATCHED" -eq 0 ]; then
      echo "❌ 越界修改告警: 文件 [$f] 不在 Allowed Files 白名单中！（疑似篡改契约或测试）"
      VIOLATION=1
    else
      echo "✅ 合规修改: $f"
    fi
  done
else
  echo "未指定 tasks.md，列出全部变更文件供人工核对："
  printf '%s\n' "$CHANGED_FILES"
fi

echo ""
echo "=== [3/4] 未完成桩标记检查 ==="
ADDED_LINES=$(git diff -U0 "$BASE_REF...$TARGET_REF" | grep -E '^\+[^+]' || true)
if printf '%s\n' "$ADDED_LINES" | grep -Eq 'TODO\(codex\)'; then
  echo "❌ 发现未清理的 TODO(codex) 桩标记！"
  VIOLATION=1
else
  echo "✅ 所有 TODO(codex) 桩已替换"
fi

echo ""
echo "=== [4/4] GPT 典型冗余坏味道扫描（供主控重点动刀参考） ==="
SMELLS=$(printf '%s\n' "$ADDED_LINES" | grep -En '(_old|_v2|Deprecated| backwards?[ -]?compat|console\.log\(|print\(|debugger)' || true)
if [ -n "$SMELLS" ]; then
  echo "⚠️ 发现疑似兼容垫片 / 调试残留行："
  printf '%s\n' "$SMELLS"
else
  echo "✅ 未命中明显调试/垫片命名特征（仍需主控执行语义级去冗余审查）"
fi

exit "$VIOLATION"
