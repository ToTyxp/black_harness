# 稳定基线与回滚规范

## 准入与切流

[assembly/_defaults.py](../assembly/_defaults.py) 的 `STABLE_RELEASES` 是回滚准入的唯一真源，稳定基线为 `3a2f9d53a8a7c4eef1735763785249425c3a2826`。切流只切换运行时和编排规则。配置、日志、业务仓与恢复凭据留在原处，资源归属见[生命周期](lifecycle.md)。

1. 记录 `releases/current` 的完整提交、插件链接和活动租约。确认本地 Git 有目标对象，保留原提交供前滚。发布脚本触发人工确认。
2. 给 `scripts/publish-release.sh` 传入 `--rollback 3a2f9d53a8a7c4eef1735763785249425c3a2826`。[发布器](../scripts/publish-release.sh)在排空前拒绝名单外目标，即使目录已存在。名单内目录缺失时从本地 Git 以 `from_git=True` 导出。现存快照损坏则停止，不覆盖现场。
3. [构建器](../assembly/build_release.py)核验只读权限、两件套布局与六个运行盒。排空前核验 `ARCHIVE_SUBDIR`、`WORKSPACE_ID_FILE` 与 `text_budget.py`，非回滚还须 `batch_edits.py`。隔离解释器加载目标快照自身的守卫、模型、审查策略。发布器核对目标与当前快照的配置根，准备失败保持原指针。
4. 排空 OCC 写入，回滚时核验续读租约，再持启动锁排空旧池，原子替换唯一指针并接通插件链接。换链异常恢复原链接。释放启动锁后冒烟，失败时二次排空再恢复。若二次排空或恢复失败，停止操作，核实实际指针、插件链接及池状态，禁止假定已回退。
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

**快照布局随名单换代**。仅支持 `bbx-runtime` 与 `bbx-conductor` 两件套。名单不再依赖某布局时，删除专用导出、验证与挂载分支，同步测试。

**墓碑读取随证据存续**。[boxes/worktree_occ/_snapshots.py](../boxes/worktree_occ/_snapshots.py) 的 `_strip_retired` 对退役字段按固定白名单校验类型并在读取时剥离。未知键或错型仍拒收。永久合入记录跨代保留读取路径，历史审查不作当前授信。

**提交与重放**。批次落盘即授予首次派发权。请求索引写失败通过 `lease_index_warning` 告警，原参重放补索引并返回原票，异参仍报 `REQUEST_CONFLICT`。归档前须核验或补齐索引。活动范围查询检查热租约和未封存父支的副手绑定，保留历史委派定点读取。

**续读交接**。按 `<config_dir>/context-leases/` 定位批次，复核签发配置与租约代次，逐票确认停止后中止。遇 `CONTEXT_LEASE_PENDING` 先用 `bbx abort` 核实停止或 `bbx wait` 处理 `SUBMITTED`，再回滚。

**前滚候选**。稳定版候选缺动态读集与冻结差异，`bbx wait` 转 `ESCALATED`（`CANDIDATE_REBUILD_REQUIRED`）。用 `bbx run` 新开回合合成、审计和验测。

**虚拟切片**。初始化先执行 `git_fence`，置 `ready=true`，`wt_real` 不建目录。落盘 `turn.deliverables` 每项仅含 `path`、`op`、`from_path`。稳定版 `bbx run` 遇开放租约报 `LEASE_REQUIRED`，遇 `ESCALATED` 或仅初始化的虚拟切片跳过建区，绑定检查报 `WORKER_GIT_DENY`。核对 `attempts_used` 不增、无可写工兵启动、无 `wt-*` 落盘。需续跑时前滚。

**副手快照**。稳定版依靠 `.git/bbx/delegation_branches/` 识别保留的工作树。父子均封存且委派结清后，全量 GC 在 `.git/bbx/archive/delegation_branches/` 为封存快照建立同名硬链接，保留原路径。活动范围查询在解码前核对设备和 inode，仅跳过同一份快照。同名重开时原子替换使旧链接失效，全量 GC 清除失效链接并补齐缺项。

**整仓搬家**。同盘移动共同父目录后，写事务持策略锁修复 Git 登记，按批次锁和切片锁顺序更新受管路径 `child_wt`、`wt_real` 和挂起重建目录，最后发布新绑定。中断后按原绑定重入，其他哈希根仍须单独证明归属。

**账本按版本隔离索引**。[索引器](../boxes/fact_ledger/_index.py)独占 `.keys-v2`，不读写或删除 `.keys-v1`。显式幂等键归 `keys`，事件 ID 和 `preflight_event_id` 归 `refs`。普通键与同名引用独立，引用按文件顺序取首条、跨日取最早回执。无锁查询遇并发替换或校验失败时从权威 JSONL 在内存补扫，不建锁不写盘。

**五类合成键**。合入回执 `merge_cli_*`、合入会话 `merge_sess_*`、会话指针 `sess_ptr_*`、计划会话 `plan_sess_*`、工具异常 `post_error_*` 只写 `idempotency_key`。合入会话保留会话标识大小写，提交前 12 位统一小写。真实事件关联仍用 `preflight_event_id`。

两版对这五类键的存在性查询与锁内去重都查 `keys` 和 `refs`。只有旧引用或只有幂等键的记录，换用另一字段重放仍返回原事件 ID。[钩子](../assembly/runtime_hook.py)的 `Stop` 在锁外解析计量事件再单锁批写。批写重放在发布索引前对命中的日账本补做 `fsync`，覆盖上次追加完整行后未同步的中断。

## 破窗里程碑换代

1. 若新格式无法由在册版本安全消费，暂停引入破坏性写入，列明受影响状态、未结作业、恢复路径与失去的回滚目标，记录决策并取得明确批准。
2. 先发布能读取两代状态、仍能与现有基线互操作的过渡里程碑。验证真实提交可从本地 Git 导出，保留可恢复的磁盘副本，核对未结租约与历史墓碑。
3. 将通过验收的完整提交纳入 `STABLE_RELEASES`，逐个验证名单成员。明确退出旧基线后再启用新写法，同步删去无调用方的快照兼容分支并更新本文。禁止临时跳过准入或清空状态换取绿灯。
4. 双向验收切流、恢复、前滚与裁剪。安全未证则维持原写法与基线。

## 双向脏态验收

运行 `python3 -B -m unittest tests.assembly.test_assembly_dirty_rollback`。[tests/assembly/test_assembly_dirty_rollback.py](../tests/assembly/test_assembly_dirty_rollback.py) 遍历稳定名单，每次往返共用业务仓、`BBX_CONFIG_DIR` 与 `BBX_LOG_DIR`。

- **队长续接**。按规范主工作树路径和实例 ID 锁定单一绑定。主工作树改名会改变绑定键，旧会话不自动迁移。关联工作树与大小写别名共用主键，任一版本首发后另一版须续接同一会话和队长，同一契约版本下拒绝重复首发和会话或层级冲突。
- **HEAD 写入**。留下带 `camp_pid`、`camp_started`、`host_released` 的中断批次、`UNKNOWN` 和 `ESCALATED` 租约、合入回执与历史、权限为 `0600` 的观测文件、七键停止证明与 `not_started` 凭据。真实入口写入 `agy_response`、预约与完成键、五类合成键及 `.keys-v2` 索引。
- **稳定版接管**。验证名单外提交不动指针，名单内快照缺盘可导出。用稳定版查询状态，以停止证明将未知租约中止为 `ABORTED`。同请求原参取原票，异参报 `REQUEST_CONFLICT`。重放 `merge-main` 墓碑并干跑 `bbx gc`。回放钩子仅新增一条响应，核验 `.keys-v2` 与日账本一致。
- **HEAD 接回**。两版均只写合成幂等键，前滚后重放仍命中原回执。检查快照保留集合，干跑识别孤儿引用，执行回收后核对引用删除与永久证据完整性。
