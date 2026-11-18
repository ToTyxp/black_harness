---
name: plan-audit
description: >-
  仅当用户显式开启 /plan 模式且明确拍板要求让 GPT-6.2 Astra Max 审核计划时激活此技能。在只读沙箱与 1M 上下文下对计划做 P0/P1 阻断项审查（最多 2 轮收敛），日常普通开发模式绝不调用。
---

# 显式 `/plan` 模式按需重装审核（`GPT-6.2 Astra Max`）

## 硬性触发前提（严禁滥用）
1. 当前会话必须处于用户显式触发的 `/plan` 模式；正常的日常开发执行流**严禁**调用本技能。
2. 即使在 `/plan` 模式下，也必须先询问并获得用户明确拍板同意后才可执行。

## 执行与收敛规则
1. 调用固定插件受控只读入口：
   ```bash
   ~/.gemini/config/plugins/codex-blackbox/skills/codex-dispatch/scripts/codex-bridge.sh run-plan-audit <repo_dir> <plan_artifact_path> <audit_out_file>
   ```
2. **最多 2 轮收敛**：仅针对会导致生产事故、边界失效或工具版本不兼容的 **P0 / P1 阻断项**修正计划；清零 P0/P1 后立即封板呈交用户（附上 Astra 核验摘要），绝不为非阻断的 P2 措辞细节无限空转。
