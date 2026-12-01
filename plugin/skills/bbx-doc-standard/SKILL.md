---
name: bbx-doc-standard
description: >-
  用户要求整理或初始化仓库文档、同步架构说明、编写现状文档或注释、归档设计取舍或撰写事故复盘时，按 BBX V9.0 仓管规程确定落点和验收方式。
---

# BBX V9.0 仓库文档规范

按 `REPO_HYGIENE.md` 的一事实一归属矩阵处理本次变更。先查看目标仓的规则入口、相关差异和权威文档。

1. **确定归属**。使用 `README.md` 介绍对外入口，用 `docs/architecture.md` 记录当前模块边界。根 `AGENTS.md` 保留长期红线和导航，`CLAUDE.md` 相对软链到它。历史取舍落入 `.agents/notes/{state}/{class}/`，随 `proposed`、`implemented`、`rejected`、`archived` 的状态变化移动原记录。个人暂存按本地排除规则保存。
2. **按 HEAD 独立可解检验改写**。假设读者只有当前提交，沿仓内链接核对现行名词、入口和约束。删除会话暗号、PR 叙述与过期说明。移动或合并内容后更新引用，保留有价值的历史证据。旧地图迁移按已授权范围执行。
3. **在复盘写出可核验的约束**。在 `docs/postmortem/` 的复盘中填写 `Guardrails`，记录防复发规则、门禁入口和回归证据。按 G.3 把可自动判定的约束接入仓库门禁，已有债务按单向棘轮处理。
4. **从仓库入口验收**。主控按 `WORKFLOWS.md` 选择 `make check-fast` 及适用检查，完整验收走 `make check`。隔离切片以冻结的 `verify_cmd` 为验测上限。
