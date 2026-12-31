# 决策笔记分类示例

表中带链接的案例取自本仓决策账本，两条删除案例为假设情境。实际盘点时，逐篇对照笔记原文、[BBX 工程约束](../../../../AGENTS.md)和[架构边界](../../../../docs/architecture.md)，核实哪些取舍仍影响下一次改动。

## 按未来决策价值选择处置方式

| 候选记录 | 建议动作 | 决定性证据 |
| --- | --- | --- |
| [契约阶梯与路径代数](../../../notes/implemented/architecture/2026-12-19-contracts-staircase-and-scope-algebra.md) | Implemented — keep active | 记录解释为何写范围相交判定与保护匹配必须分开。修改匹配器时仍需防止目录子树授权覆盖目录节点本身。 |
| 一篇记录仅列出 README 子命令表生成后的排版微调 | Implemented — delete | 确认生成器已完整表达格式，记录没有独有约束、备选取舍或排障价值。移除活跃入链，操作说明指向生成入口。 |
| [Archify 只读架构地图](../../../notes/archived/architecture/2026-12-03-archify-blackbox-atlas.md) | Implemented — archive | 架构图谱已移交仓外，旧设计仍能解释当时为何复用上游渲染器。该记录已归档，保持冻结。若待审记录仍有独有的重新引入条件，则保留活跃。 |
| [Go 调度引擎评估](../../../notes/rejected/architecture/2026-12-26-go-scheduling-engine-evaluation.md) | Rejected — keep only as a guardrail | 回传完整事件可能逆转只取摘要时的性能优势。仅当真实请求频繁重排数百个任务、调用方只需摘要且调度是主要瓶颈时，才重评迁移。 |
| 一篇废案仅讨论已退役模块内部两个旧入口的命名选择 | Rejected — delete | 核实两个入口均已消失，且取舍不适用于现有接口。没有仍会重现的陷阱。 |
| [bbx-init 仓库治理技能提案](../../../notes/proposed/architecture/2026-12-04-bbx-init-first-principles-skill.md) | Proposed — never archive | 提案仍待确定与仓外巡检工具的交接边界。保留提案和未决条件，不能因等待时间长就归档。若明确放弃，再判断是否仍需警示。 |

## 新提案与旧决定重叠

假设新提案调整回滚前的校验顺序。对照[资源生命周期与回滚决策](../../../notes/implemented/architecture/2026-12-25-stateful-resource-lifecycle-and-rollback-governance.md)和[回滚规范](../../../../docs/rollback.md)，分别核实稳定基线的选择依据与回滚目标缺盘时的处置是否受影响。

- 仅提出新顺序时，保留旧实施记录，在提案中链接现行决定并写明拟改变的部分。
- 新顺序落地后，若只有旧记录解释目标缺盘时的处置理由，保留活跃并标清两篇记录的适用范围。
- 新决定完整覆盖旧约束后，若旧记录仍解释重要迁移代价，就在同一交付中归档。若仅重复现行步骤且没有独有取舍，就删除并修复入链。

## 发现实施记录残留计划

遇到 `implemented` 下仍有 `## Plan` 的记录，逐项对照实现与测试。已交付的结论写入 `## Decision`，保留备选方案和否决理由，清除计划章节。未决部分按[账本状态机](../../../notes/README.md)保留为提案，不能靠删除标题掩盖实施缺口。

## 归档中的旧链接

架构地图的归档说明仍指向[剥离事后治理层的决定](../../../notes/archived/architecture/2026-12-07-strip-posthoc-and-force-ask-merge.md)原先的实施路径。两篇记录均已冻结，保留旧引用。活跃页面需要历史证据时改链到归档位置，需要现行规则时改链到权威文档。

新归档记录即使引用旧位置，也要逐字节核对移动前后的正文，保持正文和出链原样。
