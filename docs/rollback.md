# 稳定基线与回滚规范

## 准入与切流

[assembly/_defaults.py](../assembly/_defaults.py) 的 `STABLE_RELEASES` 仅允许回滚至 `3a2f9d53a8a7c4eef1735763785249425c3a2826`。仅切换运行时与编排规则，配置、日志、业务仓与恢复凭据不动，见[生命周期](lifecycle.md)。

1. 记录 `releases/current` 的完整提交、插件链接与活动租约。确认本地 Git 有目标对象，保留原提交供前滚。发布须人工确认。
2. [发布器](../scripts/publish-release.sh)接收 `--rollback 3a2f9d53a8a7c4eef1735763785249425c3a2826`。排空前拒绝名单外目标。快照缺失时从本地 Git 以 `from_git=True` 导出，损坏则停。
3. 排空前，[构建器](../assembly/build_release.py)核验只读权限、两件套、六个运行盒、`ARCHIVE_SUBDIR`、`WORKSPACE_ID_FILE` 和 `text_budget.py`，非回滚还验 `batch_edits.py`。隔离加载目标守卫、模型、审查策略。发布器比对两版配置根，失败不切换。
4. 排空 OCC 写入，回滚时查续读租约。持启动锁排空旧池，原子换指针并接通插件，换链失败复原。解锁后冒烟，失败则再次排空并恢复。任一步补救失败即停，核查指针、链接和池。
5. 核对 `bbx status <repo>` 的批次、租约和合入历史。前滚执行 `./scripts/publish-release.sh --target-sha <完整提交>`，再核对状态、事件回放和 `bbx gc <repo>` 干跑结果。

冒烟后保留 `current + prev + STABLE_RELEASES`。`prev` 仅留上代，不自动取得 `--rollback` 资格。其余移出清理，告警须核实残留。

## 磁盘状态四分法

| 状态 | 典型内容 | 演进红线 |
| --- | --- | --- |
| 在途可变状态 | 开放租约、工兵营身份、挂起合入与委派 | 两版均验身份、代次和状态。停止未证则占位，禁推定成功或重派 |
| 永驻证据 | 票据、合入墓碑、停止与退费证明 | 原参可重放，异参拒绝，历史可验。禁批量覆写或随快照裁剪 |
| 只追加事实 | 日 JSONL、尝试阶段键、会话指针 | 保留事件 ID、去重域和最早回执。跨版不重计、不丢事件 |
| 可重建派生物 | 索引、热池快照、只读发布目录 | 从事实或 Git 对象重建。缓存不得改写事实，观测不得授权解封 |

## 兼容代码的退役条件

**快照布局随名单换代**。仅支持 `bbx-runtime` 与 `bbx-conductor`。布局退出名单即删专用导出、验证与挂载分支，同步测试。

**墓碑读取随证据存续**。[boxes/worktree_occ/_snapshots.py](../boxes/worktree_occ/_snapshots.py) 的 `_strip_retired` 读取时按白名单验型并剥离退役字段，拒收未知键。合入记录跨代可读，历史审查不作当前授信。

**提交与重放**。批次落盘才派发。索引写失败报 `lease_index_warning`，原参补索引返原票，异参报 `REQUEST_CONFLICT`。归档前查补索引。活动范围查热租约及未封存父支的副手绑定，历史委派可定点读。

**回滚阻断**。`<config_dir>/context-leases/` 仅在首次 `need_context` 续读前登记，回合结算或 `ABORTED` 落盘后清除。排空后核验仓库、运行器、代次和逐票停止证明。`unused` 续读尾票仍须证明未启动，前序扣费保留。无法确认停止时报 `CONTEXT_LEASE_PENDING`，保留占位与指针。

**候选隔离**。已结算候选、暂存和中断变基允许回滚。纯 Git 提交在 `Verify` 后写 `Format: f3-pure-git`，稳定版 `wait`、`reverify` 和 `land-batch` 审计时报 `GIT_FENCE_DENY`。变基用 `pending_f3_rebase`，稳定版只认 `pending_rebase`。前滚用 `run --rebase-target` 或 `run --continue` 续跑。

**合流中断**。单租约用 `pending_landing`、`lease_id`，稳定版 `wait`、`abort` 可对账。互斥的 `pending_f3_landing` 供 `land-batch` 和多租约吸纳共用。后者记 `mode="absorb_group"`、`lease_ids` 和逐片 `group_verifies`。首片原租约存 `anchor_lease`，原槽以绑定 `publishing-<run_id>` 的 `UNKNOWN` 哨兵阻断稳定版单独撤销和混合批次手动合流，其余成员由 `publication_leases` 占位。

**组对账**。稳定版 `open_leases` 保锁，`wait`、`abort`、`land-batch` 均拒绝放行。前滚后 `wait` 或 `abort` 查组提交从目标分支是否可达。可达则全组补结为 `ABSORBED`，未发布则恢复检出，全组回到 `SUBMITTED`。重入不重复发布，`land-batch` 禁接管。

**前滚**。复验沿用原导出读集，续接继承工兵读集。旧候选缺读集时 `bbx wait` 转 `ESCALATED`（`CANDIDATE_REBUILD_REQUIRED`）。`update-spec` 更改内联编辑时核验旧导出，退至基线并记 `SUPERSEDED_LEGACY_CANDIDATE`。`bbx recast` 核验来源和引用后可撤销未合流暂存、中断变基或重铸，保留回合、用量与草稿。已停未就绪片可直接 `bbx run`。

**虚拟切片**。初始化先验 `git_fence`，置 `ready=true`，不建 `wt_real`。`turn.deliverables` 仅含 `path`、`op`、`from_path`。稳定版 `bbx run` 遇开放租约报 `LEASE_REQUIRED`，虚拟片（含 `--rebase-target`）报 `WORKER_GIT_DENY`。纯 Git 接管清空 `workspace_generation`，退役与恢复同快照落盘。再次回滚无可写工兵，`attempts_used` 不增。

**副手快照**。稳定版按 `.git/bbx/delegation_branches/` 识别保留工作树。父子封存且委派结清后，全量 GC 在 `.git/bbx/archive/delegation_branches/` 为快照建同名硬链接，保留原路径。活动范围查询按设备和 inode 跳过同一快照。同名重开原子替换后，GC 清除失效链接并补齐缺项。

**整仓搬家**。同盘搬迁后持策略锁修复 Git，依次持批次锁、切片锁更新 `child_wt`、`wt_real`、挂起目录与定位记录，再发布绑定。旧定位须验回合才迁移。中断按原绑定重入，其他哈希根另验归属。

**索引隔离**。[索引器](../boxes/fact_ledger/_index.py)独占 `.keys-v2`，不碰 `.keys-v1`。幂等键归 `keys`，事件 ID 和 `preflight_event_id` 归 `refs`，同名互不影响。引用取文件首条，跨日取最早回执。并发替换或校验失败时在内存补扫 JSONL，不加锁、不写盘。

**五类合成键**。合入回执 `merge_cli_*`、合入会话 `merge_sess_*`、会话指针 `sess_ptr_*`、计划会话 `plan_sess_*`、工具异常 `post_error_*` 只写 `idempotency_key`。合入会话保留会话标识大小写，提交前 12 位统一小写。真实事件关联仍用 `preflight_event_id`。

两版查重均查 `keys` 和 `refs`，锁内去重亦然。五类键跨字段重放仍返原事件 ID。[钩子](../assembly/runtime_hook.py)的 `Stop` 锁外解析计量事件，单锁批写。重放时先对命中的日账本补做 `fsync`，再发布索引。

## 破窗里程碑换代

1. 在册版本不能安全读取新格式时暂停切换，记录受影响状态、未结作业、恢复路径及失去的回滚目标，取得明确批准。
2. 先发布兼读两代且与基线互通的版本，验本地 Git 导出，备份磁盘，核对租约和墓碑。
3. 将验收通过的完整提交逐个纳入 `STABLE_RELEASES` 并验证。旧基线退出后才启用新写法，删退役分支并更新本文。禁绕过准入或清空状态。
4. 双向验收切流、恢复、前滚和裁剪。安全未证则保留原写法与基线。

## 双向脏态验收

运行 `python3 -B -m unittest tests.assembly.test_assembly_dirty_rollback` [遍历稳定名单](../tests/assembly/test_assembly_dirty_rollback.py)，往返共用业务仓、`BBX_CONFIG_DIR` 与 `BBX_LOG_DIR`。

- **队长续接**。主工作树规范路径与实例 ID 定键，关联树与大小写别名共用，改名不迁移。跨版续接原会话和队长，同契约版本拒绝重复首发、会话或层级冲突。
- **HEAD 写入**。留下带 `camp_pid`、`camp_started`、`host_released` 的中断批次、`UNKNOWN` 和 `ESCALATED` 租约、合入回执与历史、权限为 `0600` 的观测文件、七键停止证明与 `not_started` 凭据。真实入口写入 `agy_response`、预约与完成键、五类合成键及 `.keys-v2` 索引。
- **稳定版接管**。名单外不动指针，名单内缺快照可导出。查状态，凭停止证明将未知租约转为 `ABORTED`。原参返原票，异参报 `REQUEST_CONFLICT`。重放 `merge-main` 墓碑，干跑 `bbx gc`。钩子回放仅增一条响应，`.keys-v2` 与日账本一致。
- **组发布断电**。分别在检出更新至引用推进之间、引用推进至日志结清之间回滚，验保锁和前滚对账。
- **HEAD 接回**。核验合成幂等键重放、保留快照和孤儿引用干跑结果。回收后复查删除结果及永久证据。
