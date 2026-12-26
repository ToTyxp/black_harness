# 并行分支全完后顺次合入与 git merge main 同步策略

Status: implemented

## Decision

当主控并发派出多个 `feat/*` 分支队长时，等待全部并行分支完成收口并清空分支内所有开放批次后，再按顺序逐支执行 `bbx merge-main` 合入 `main`（并行干活期间 `main` 保持冻结，不中途打断任何分支队长）。前一支合入导致 `main` 前进后，后续落后分支由主控通过 `send_message` 打回对应分支队长，在已登记的 `child_wt` 内执行 `git merge main` 同步上游并针对合并后的新组合重跑集成复验，产出新的可快进 `verified_sha` 后再交回主控合入；若上游 `main` 改动触及该分支 `lock.protect` 锁定文件，队长停止并显式交回主控处理。

同步方式采用 `git merge main` 而非 `git rebase main`，既满足 `merge-main` 要求 `main` 为 `HEAD` 祖先的快进前提，又完整保留此前所有已合流切片的 `landed_oid` 祖先链，确保 `merges/*.json` 记账与 `bbx gc --apply` 克隆/引用回收不断链，且无需在 `worktree_occ` 新增任何重基重写映射状态。同时 [worktree_occ/_snapshots.py](../../../../boxes/worktree_occ/_snapshots.py) 在 `merge-main --cleanup` 推进 `main` 前检查 `child_wt` 工作树干净性，避免主干前进后才因脏树失败。

## Alternatives considered

- **允许各分支完成一支立即合入一支，并在 `child_wt` 内运行原生 `git rebase main`**：原生 `rebase` 会重写历史提交 SHA，使旧 `landed_oid` 脱离新 `HEAD` 祖先链，直接导致 `merge-main` 漏记处置记录、`bbx gc` 永久漏回收旧切片工作树与引用；且并行进行中移动 `main` 会迫使未关闭批次中途重基并触发 `land-batch` / `run --rebase-target` 失败。
- **坚持线性 `rebase` 并在 `worktree_occ` 新增受控重基映射表供 `gc` 追踪**：会为极低频的多分支分叉场景在 OCC 事务状态机中引入额外的重写映射表与崩溃恢复复杂度，违背克制立项与减法原则；改用 `git merge main` 以零新状态达成同等快进交付与完整回收。
