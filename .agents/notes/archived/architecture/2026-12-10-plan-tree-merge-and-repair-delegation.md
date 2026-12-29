# Plan 树合流与返修授权

Status: archived

归档说明：文中「写代码的子分支在合流前各自审查差异」的早期规则已被树干出口集中三态审查（子支禁调 bbx_review、仅凭冻结门禁交卷）取代；Plan 树扁平命名与主控续批轮次上限现由 .agents/notes/implemented/architecture/2026-12-21-trunk-exit-three-mode-review.md 与 docs/architecture/review-delivery.md 承接。

## Decision

每个 Plan 通过冻结的 `base_ref` 建树。单线在 `feat/<plan>` 分波交付，多方向用扁平命名 `feat/<plan>--<sub>`，避免 Git 引用路径冲突。主控用 `merge-branch` 将子分支快进到冻结的父分支，OCC 记录合流及审查证据。树干合回 `main` 时由 `merge-main` 触发人工裁决。[运行时拓扑](../../../../docs/architecture.md)

写代码的分支在合流前审查差异。纯汇总树干调用同一个 `bbx_review`，运行时确认整支差异由已通过审查的合流链覆盖，并实跑冻结的总门禁。队长每次可修复复审 2 轮，主控根据根因和收敛证据在已锁定边界内最多续批 3 次，单分支累计至多 8 轮。原地打转、需改锁定边界或额度用尽时交用户裁决。[派工与合流手册](../../../../boxes/conductor/rules/WORKFLOWS.md)

## Alternatives considered

- **子分支各自合回 `main`**。每个方向都产生一次主干确认，还会推动其他方向的基准。Plan 树把集成留在父分支，用户在树干交付时裁决。
- **给 `review` 增加跳过模型开关**。调用方无法凭参数证明全部改动来自已审合流。运行时根据快照和提交链决定是否足以采用总门禁证据。
- **在运行时持久化返修配额**。是否仍在收敛、是否改变锁定边界由主控根据实证判断，轮次上限由编排规则约束。
