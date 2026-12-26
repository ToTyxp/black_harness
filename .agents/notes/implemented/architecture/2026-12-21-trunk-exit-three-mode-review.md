# 树干出口三态集中审查与历史回执显式转换

Status: implemented

## Decision

正式分支审查 `bbx_review` 仅服务 `base_ref` 为 `refs/heads/main` 的交付树干出口，在 [审查策略](../../../../review-policy.json) 与 `contracts/policies/review_policy.py` 中收敛为 `trunk_final`、`incremental`、`gate_only_skip` 三态。Plan 子分支与委派分支禁止调用 `bbx_review`：OCC 开审入口优先对委派分支返回 `DELEGATION_REVIEW_DENIED`，其余非 `refs/heads/main` 分支在 OCC 开审入口、审查引擎预检前与归档提交处三道硬锁统一返回 `SUBBRANCH_REVIEW_DISALLOWED`，不创建隔离 CoW 检出、不调用模型也不归档报告。子支与委派统一凭确定性 `gate`、排他写范围与纯 Git 合流事实交卷，中途语义探查走无状态的 `bbx_exec`。[运行时拓扑](../../../../docs/architecture.md)

`trunk_final` 承担全树交付完整性审查义务。审查引擎在隔离 CoW 检出中实跑冻结总门禁 `make check`，注入一手 `plan`（无计划时按冻结的 `branch_goal`）、`trunk_direct_commit_files` 与纯事实 `merged_children`（`child_ref`、`verified_sha`、`parent_before`、`parent_after`、`changed_files`），逐项核对计划交付物、跨支接口接缝以及无人认领或假设由他支完成的遗漏任务。`incremental` 仅在同一实例目标与契约未变、历轮 SHA 与合流落点连续可追溯至覆盖当前全部子支的 `trunk_final` 时启用；证据断链或同 SHA 新增合流落点一律回退 `trunk_final`。树干获得连续可追溯的 `trunk_final` `PASS`（`intent_aligned == true`）且覆盖全部合流节点后，若运行时证明仅发生零交集同步 `main` 并通过最新隔离 CoW 总门禁，统一允许进入 `gate_only_skip`。[派工与合流手册](../../../../boxes/conductor/rules/WORKFLOWS.md)

`contracts/ports/worktree_contract.py` 从 `MergedChildRecord`、`BranchReviewRecord` 与 `BranchReviewSnapshot` 移除子支审查专属字段。`boxes/worktree_occ/_snapshots.py` 在读取 `.git/bbx/` 实例快照、合入回执与待恢复记录时，仅对固定退役键白名单执行严格类型校验并剥离，未知杂键或类型不符值仍报 `BAD_BRANCH_SNAPSHOT`；`contracts/ports/review_contract.py` 的 `has_frozen_objective_evidence` 要求追溯根 `review_mode == "trunk_final"`，历史 `trunk_seam` 或 `subbranch` 记录不升级为树干终审授信。同时，`assembly/build_release.py` 的 `validate_release_snapshot(rollback=True)` 通过独立子进程调用目标快照自身的策略加载器执行自校验，保证新旧策略快照之间可安全回滚且对损坏快照维持失败闭合。[发版装配](../../../../assembly/build_release.py)

## Alternatives considered

- **继续保留子分支独立正式审查与 `trunk_seam` 接缝审查**。子支在局部上下文中生成的假设与待办仍需树干重核，跨支语义接缝与父计划漏项只能在合流后的完整树上判定，双重正式审查增加热池占用与持久化耦合而无法免除树干全案核验。
- **在公开端口数据类中长期保留可空的历史子审字段**。保留无生产者的空气字段会污染当前契约并在消费端诱发死分支；改为在存储读取边界用显式退役键类型表剥离，既兼容既有 `.git/bbx/` 历史记录，又保持内存契约最小闭合且不吞未知脏键。
- **回滚校验复用当前工作树的最新策略加载器**。策略枚举收缩后，用新加载器校验旧发版快照会因合法历史枚举值被拒而阻断应急回滚；在 `rollback=True` 时调用目标快照自身的策略模块自校验，兼顾回滚可达性与策略完整性检查。
