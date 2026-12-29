# 副队长层级委派租约、终验前缩圈退租与零交集兄弟合流

Status: implemented

## Decision

当单波独立切片超过单批槽位上限或重子块需多波内部拆解且具备独立聚焦门禁时，分支队长经 `bbx_delegate` 与 [bbx-deputy-lead.md](../../../../boxes/conductor/agents/bbx-deputy-lead.md) 开启单层子域委派（主控 → 队长 → 副队长 → 只读工兵）。生命周期由四态 `DelegationLease`（`ACTIVE`、`ABSORBED`、`ESCALATED`、`ABORTED`）与五动作闭合，流程细则见[执行与并发控制](../../../../docs/architecture/execution-occ.md)与[委派实现](../../../../boxes/worktree_occ/_delegations.py)。

安全守卫将副队长封锁在父支排他写集真子集与父子保护并集内，物理禁止二次委派、`merge-main` 与 `bbx_review`，副队长仅凭冻结快速检查与聚焦单测绿灯交卷。主队长可在副队长进入终验前用 `shrink` 零中断收回未触碰路径（故规划拆片须按模块拆分单测，避开巨石测试文件锁死退租性）；同一父支下多条零交集兄弟委派，仅在其他活跃兄弟不含 `UNKNOWN` 失联子工兵时才允许顺次 `merge-branch` 合流，全部跨支接缝留待父树干集中审查。

## Alternatives considered

- **为 `DelegationLease` 增设第五态 `ORPHAN_PARKED` 或在 `model-policy.json` 增设 `deputy` 角色策略**：失联未证子工兵已由工兵租约 `UNKNOWN` 占位阻断合流，副队长沿用宿主选模而不经 `codex_runner`，增设零消费状态与空气配置会打破最小闭合。
- **允许副队长递归再委派或独立调用 `bbx_review`**：多层套娃拉长唤醒链路并切碎上下文边界，子支独立审查也无法免除父树干合流后的全案接缝复核。
- **在其他活跃兄弟委派仍含 `UNKNOWN` 失联子工兵时放行 `merge-branch`**：未证停止的失联票据可能跨越父支基线推进，阻断合流至核清才守住排他边界。
- **多个委派模块共用同一巨石测试文件**：共用测试会迫使委派锁死整份单测，导致 `shrink` 无法提前退回未动子模块及其测试所有权。
