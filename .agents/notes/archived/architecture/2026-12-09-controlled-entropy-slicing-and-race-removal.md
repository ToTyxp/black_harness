# 受控熵增拆片与移除 `--race`

Status: archived

归档说明：文中基于同步 work + handoff 允许同批切片并发修改同一文件不同区块并否决严格互斥写集的早期方案，已被 ScopeAtom 排他写所有权、集中注册表按输入分片与纯 Git 原子组发布取代（--race 维持永久退役），现行设计见 .agents/notes/implemented/architecture/2026-12-19-contracts-staircase-and-scope-algebra.md 与 .agents/notes/implemented/architecture/2026-12-29-phase2-verify-group-publish-and-edit-compiler.md。

## Decision

切片采用 Map-Reduce。改动集中在同一个强耦合模块群时用单片交付，其余按稳定接口粗切并行。顺序无关的入口或注册表允许切片各改不同区块，依赖优先级或唯一键的枢纽先划清归属。队长负责合流后的语义收敛。日常由 `flash` 在 `child_wt` 做薄接线，较大的语义冲突交原切片通过 `--rebase-target` 修复或由专门工兵收敛，高耦合分支由 `inherit` 队长深度整合。各档均遵守 `protect` 和两轮审查上限。[队长规程](../../../../boxes/conductor/agents/bbx-squad-lead.md)

`work` 通过 `handoff` 先将通过验测且兼容的切片部分合入 `child_wt`，回执列出工兵失败与合流冲突。以原 `run_id` 重试时先恢复 `pending_landing`，再派未落票切片。同文件改动经 `git merge-tree` 重放，宿主在干净检出中对最终候选树执行共享路径涉及的去重验测命令。共享验测失败时，`handoff` 逐片重放并隔离触发失败的切片，其余兼容切片仍可落票。全量合流模式遇到共享验测失败即停止推进目标引用。[派工实现](../../../../boxes/worktree_occ/_engine.py) · [合流实现](../../../../boxes/worktree_occ/_landing.py)

竞跑接口 `--race` 退出 `work` 和 `run` 的 CLI 和 MCP 契约，OCC 移除相应状态和回合分支。五仓共 239 次运行的采样中，竞跑触发数为零。并发资源用于独立切片，同批兼容的成果由部分合流保留。[CLI 与 MCP 契约](../../../../contracts/cli/cli_contract.py)

## Alternatives considered

- **要求所有切片拥有严格互斥的文件集合**。共享一个顺序无关的注册表也会迫使独立功能串行。共享路径的终树验测和队长整合可以处理文本合流之后的语义冲突。
- **保留同一切片的多工兵竞跑**。采样没有显示采用需求，竞跑需要额外维护验测、选胜与恢复分支。
- **接入 T3 Code 承接分支编排**。其原生 `git worktree` 模型与 BBX 的隔离克隆边界不同。Git checkpoint 分叉、薄多模型适配和异步句柄保留为独立演进选项。
- **调整 `bbx_review` 流程**。宿主 `gate` 失败短路和零交集免重审暂缓，待真实交付的分段耗时表明审查仍是瓶颈时再评估。
