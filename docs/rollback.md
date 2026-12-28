# 稳定基线与回滚规范

## 准入与切流

[assembly/_defaults.py](../assembly/_defaults.py) 的 `STABLE_RELEASES` 仅允许回滚至 `3a2f9d53a8a7c4eef1735763785249425c3a2826`。仅切换运行时与编排规则，配置、日志、业务仓与恢复凭据不动，见[生命周期](lifecycle.md)。

1. 记录 `releases/current` 的完整提交、插件链接与活动租约。确认本地 Git 有目标对象，保留原提交供前滚。发布须人工确认。
2. [发布器](../scripts/publish-release.sh)接收 `--rollback 3a2f9d53a8a7c4eef1735763785249425c3a2826`。排空前拒绝名单外目标。快照缺失时从本地 Git 以 `from_git=True` 导出，损坏则停。
3. [构建器](../assembly/build_release.py)核验只读权限、两件套布局与六个运行盒。排空前核验 `ARCHIVE_SUBDIR`、`WORKSPACE_ID_FILE` 与 `text_budget.py`，非回滚还须 `batch_edits.py`。隔离解释器加载目标快照自身的守卫、模型、审查策略。发布器核对目标与当前快照的配置根，准备失败保持原指针。
4. 排空 OCC 写入，回滚时核验续读租约，再持启动锁排空旧池，原子替换唯一指针并接通插件链接。换链异常恢复原链接。释放启动锁后冒烟，失败时二次排空再恢复。二次排空或恢复失败则停，核实指针、插件链接与池状态。
5. 核对 `bbx status <repo>` 的批次、租约和合入历史。前滚执行 `./scripts/publish-release.sh --target-sha <完整提交>`，再核对状态、事件回放和 `bbx gc <repo>` 干跑结果。

冒烟后保留 `current + prev + STABLE_RELEASES`。`prev` 仅留上代，不自动取得 `--rollback` 资格。其余移出清理，告警须核实残留。

## 磁盘状态四分法

| 状态 | 典型内容 | 演进红线 |
| --- | --- | --- |
| 在途可变状态 | 开放租约、工兵营身份、挂起合入与委派 | 双向识别身份、代次与状态。未知停止保留占位，禁止用缺省值推定成功或放行重派 |
| 永驻证据 | 请求票据、合入墓碑、停止与退费证明 | 保持原请求可重放、异参可拒绝、历史证明可验证。禁止批量覆写或随快照裁剪 |
| 只追加事实 | 按日 JSONL、尝试阶段键与会话指针 | 保留事件 ID、去重域和最早回执语义。两版交替追加不得重复计费或丢失事件 |
| 可重建派生物 | 索引、热池观测快照、只读发布目录 | 以原始事实或 Git 对象重建。缓存失效不得改写事实，观测值不得授权解封 |

## 兼容代码的退役条件

**快照布局随名单换代**。仅支持 `bbx-runtime` 与 `bbx-conductor`。布局退出名单即删专用导出、验证与挂载分支，同步测试。

**墓碑读取随证据存续**。[boxes/worktree_occ/_snapshots.py](../boxes/worktree_occ/_snapshots.py) 的 `_strip_retired` 读取时按白名单验型并剥离退役字段，拒收未知键。合入记录跨代可读，历史审查不作当前授信。

**提交与重放**。批次落盘授权首次派发。请求索引写失败报 `lease_index_warning`，原参重放补索引并返回原票，异参报 `REQUEST_CONFLICT`。归档前核验或补齐索引。活动范围查询检查热租约和未封存父支的副手绑定，保留历史委派定点读取。

**回滚阻断**。`<config_dir>/context-leases/` 仅在首次 `need_context` 续读前登记，回合结算或 `ABORTED` 落盘后清除。排空后核验仓库、运行器、代次和逐票停止证明。`unused` 续读尾票仍须证明未启动，前序扣费保留。无法确认停止时报 `CONTEXT_LEASE_PENDING`，保留占位与指针。

**候选隔离**。已结算候选、暂存和中断变基允许回滚。纯 Git 提交在 `Verify` 后写 `Format: f3-pure-git`。稳定版只接受三行正文，`wait`、`reverify` 和 `land-batch` 审计时报 `GIT_FENCE_DENY`。纯 Git 变基独占 `pending_f3_rebase`，稳定版只认 `pending_rebase`。前滚用 `run --rebase-target` 或 `run --continue` 续跑。

**前滚**。旧候选缺动态读集，`bbx wait` 转 `ESCALATED`（`CANDIDATE_REBUILD_REQUIRED`）。`update-spec` 更改内联编辑时，核验旧导出，尖端退至基线，撤销原因记为 `SUPERSEDED_LEGACY_CANDIDATE`。`bbx recast` 核验来源和引用后可撤销未合流暂存、中断变基或重铸，保留回合、用量与草稿。已停未就绪片可直接 `bbx run`。

**虚拟切片**。初始化先验 `git_fence`，置 `ready=true`，不建 `wt_real`。`turn.deliverables` 仅含 `path`、`op`、`from_path`。稳定版 `bbx run` 遇开放租约报 `LEASE_REQUIRED`，虚拟片（含 `--rebase-target`）报 `WORKER_GIT_DENY`。纯 Git 接管清空 `workspace_generation`，退役与恢复同快照落盘。再次回滚无可写工兵，`attempts_used` 不增。

**副手快照**。稳定版按 `.git/bbx/delegation_branches/` 识别保留工作树。父子封存且委派结清后，全量 GC 在 `.git/bbx/archive/delegation_branches/` 为快照建同名硬链接，保留原路径。活动范围查询按设备和 inode 跳过同一快照。同名重开原子替换后，GC 清除失效链接并补齐缺项。

**整仓搬家**。同盘搬迁后持策略锁修复 Git，依次持批次锁、切片锁更新 `child_wt`、`wt_real`、挂起目录与定位记录，再发布绑定。旧定位须验回合才迁移。中断按原绑定重入，其他哈希根另验归属。

**账本按版本隔离索引**。[索引器](../boxes/fact_ledger/_index.py)独占 `.keys-v2`，不读写或删除 `.keys-v1`。显式幂等键归 `keys`，事件 ID 和 `preflight_event_id` 归 `refs`。普通键与同名引用独立，引用按文件顺序取首条、跨日取最早回执。无锁查询遇并发替换或校验失败时从权威 JSONL 在内存补扫，不建锁不写盘。

**五类合成键**。合入回执 `merge_cli_*`、合入会话 `merge_sess_*`、会话指针 `sess_ptr_*`、计划会话 `plan_sess_*`、工具异常 `post_error_*` 只写 `idempotency_key`。合入会话保留会话标识大小写，提交前 12 位统一小写。真实事件关联仍用 `preflight_event_id`。

两版对这五类键的存在性查询与锁内去重都查 `keys` 和 `refs`。只有旧引用或只有幂等键的记录，换用另一字段重放仍返回原事件 ID。[钩子](../assembly/runtime_hook.py)的 `Stop` 在锁外解析计量事件再单锁批写。批写重放在发布索引前对命中的日账本补做 `fsync`，覆盖上次追加完整行后未同步的中断。

## 破窗里程碑换代

1. 若新格式无法由在册版本安全消费，暂停引入破坏性写入，列明受影响状态、未结作业、恢复路径与失去的回滚目标，记录决策并取得明确批准。
2. 先发布能读取两代状态、仍能与现有基线互操作的过渡里程碑。验证真实提交可从本地 Git 导出，保留可恢复的磁盘副本，核对未结租约与历史墓碑。
3. 将通过验收的完整提交纳入 `STABLE_RELEASES`，逐个验证名单成员。明确退出旧基线后再启用新写法，同步删去无调用方的快照兼容分支并更新本文。禁止临时跳过准入或清空状态换取绿灯。
4. 双向验收切流、恢复、前滚与裁剪。安全未证则维持原写法与基线。

## 双向脏态验收

运行 `python3 -B -m unittest tests.assembly.test_assembly_dirty_rollback` [遍历稳定名单](../tests/assembly/test_assembly_dirty_rollback.py)，往返共用业务仓、`BBX_CONFIG_DIR` 与 `BBX_LOG_DIR`。

- **队长续接**。按主工作树规范路径与实例 ID 绑定，改名换键，旧会话不自动迁移。关联工作树与大小写别名共用主键。跨版续接同一会话和队长，同契约版本拒绝重复首发、会话或层级冲突。
- **HEAD 写入**。留下带 `camp_pid`、`camp_started`、`host_released` 的中断批次、`UNKNOWN` 和 `ESCALATED` 租约、合入回执与历史、权限为 `0600` 的观测文件、七键停止证明与 `not_started` 凭据。真实入口写入 `agy_response`、预约与完成键、五类合成键及 `.keys-v2` 索引。
- **稳定版接管**。验证名单外提交不动指针，名单内快照缺盘可导出。用稳定版查询状态，以停止证明将未知租约中止为 `ABORTED`。同请求原参取原票，异参报 `REQUEST_CONFLICT`。重放 `merge-main` 墓碑并干跑 `bbx gc`。回放钩子仅新增一条响应，核验 `.keys-v2` 与日账本一致。
- **HEAD 接回**。两版均只写合成幂等键，前滚后重放仍命中原回执。检查快照保留集合，干跑识别孤儿引用，执行回收后核对引用删除与永久证据完整性。
