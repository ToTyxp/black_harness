---
name: bbx-spec
description: >-
  当用户输入 /bbx-spec 或提出新功能/模块需求时激活此技能。先同步 openspec/atlas.md 黑盒职责地图与可视化看板，以 User & Designer 视角完成高可读场景纠偏或 design-decisions.md 沉淀，确认后在独立契约分支提交 K。
---

# 职责地图先行、设计师纠偏与契约分支立项（`/bbx-spec` · `B0 -> K`）

1. **先画地图再谈细节（防长尾遗忘）**：
   - 从当前绿色基线 `B0` 切出契约变更分支 `contract/<change-id>`（严禁污染 `main`）。
   - 先更新目标仓库 `openspec/atlas.md` 与右侧可视化状态看板 Artifact（`architecture_atlas.md` 或运行 `/bbx-panel` 刷新右侧看板），明确每个黑盒“只管什么、不管什么、上下游是谁”。
2. **面向 User & Designer 的高可读决策分流**：
   - 任何向用户发起的提问，首行必须带定位头：`📍 当前黑盒：[名称]（上游 -> [当前] -> 下游）｜ 只管：... ｜ 不管：...`。
   - **点状分叉**：正文用大白话展示用户体感场景对比，`ask_question` 按钮严格限制在 **≤ 20 字纯产品结论**（严禁出现函数名、参数符号或代码术语）。
   - **面状设计意图**：复杂交互脉络或产品调性写入 `openspec/changes/<id>/design-decisions.md`。**硬门槛**：必须等用户确认（`Confirmed By User: confirmed`），并将所有影响可观察行为的决定编译进 `K` 的契约单测（若 `K` 已冻结则生成 `K'` 并使受影响模块旧票失效）后，才允许进入编码。
3. **量化耦合度与评审等级并提交固定 `K`**：
   - 在 `tasks.md` 完整填写机器可解析字段：`Module ID`、`Approved Baseline (B0)`、`Coupling Profile (S/Ce/I)`、`Worker Tier (sol|astra)`、`Review Policy (fast-gate|dual-judge)` 及两级测试命令：
     - `S <= 1` 且 `Ce <= 2` 且 `I <= 2` 且未改公共地基 -> `Worker Tier: sol` + `Review Policy: fast-gate`
     - 其余情况 -> `Worker Tier: astra` + `Review Policy: dual-judge`
   - 若本次为阶段里程碑封板批次，调用固定插件脚本为 `K_sha` 持久登记候选双审策略：
     ```bash
     python3 ~/.gemini/config/plugins/codex-blackbox/skills/bbx-gate/scripts/set-review-policy.py require-candidate-dual-judge --repo <repo_dir> --target-sha <K_sha> --reason milestone
     ```
