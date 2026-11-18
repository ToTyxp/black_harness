---
name: bbx-plan-max
description: >-
  当用户输入 /bbx-plan-max（或显式开启 /plan 模式且明确拍板要求让 GPT-6.2 Astra Max 审核计划）时激活此技能。在只读沙箱与 1M 上下文下对计划做 P0/P1 阻断项审查（最多 2 轮收敛），日常普通开发模式绝不自动调用。
---

# 显式重装计划终审（`/bbx-plan-max` · `GPT-6.2 Astra Max`）

## 硬性触发前提（严禁滥用）
1. 仅当用户在聊天框主动输入 `/bbx-plan-max`，或处于 `/plan` 模式且明确拍板同意后才可执行；正常的日常编码执行流**严禁**调用本技能。

## 执行与收敛规则
1. 调用固定插件受控只读入口：
   ```bash
   ~/.gemini/config/plugins/codex-blackbox/skills/bbx-codex/scripts/codex-bridge.sh run-plan-audit <repo_dir> <plan_artifact_path> <audit_out_file>
   ```
2. **最多 2 轮收敛**：仅针对会导致生产事故、边界失效或工具版本不兼容的 **P0 / P1 阻断项**修正计划；清零 P0/P1 后立即封板呈交用户（附上 Astra 核验摘要），绝不为非阻断的 P2 措辞细节无限空转。
