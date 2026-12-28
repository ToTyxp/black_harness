# 执行与并发控制

- Domain: execution-occ
- Owns: `boxes/worktree_occ/`, `boxes/codex_runner/`, `boxes/agy_relay/`, `assembly/bbx_job_host.py`, `assembly/container.py`
- Contracts: `contracts/ports/worktree_contract.py`, `contracts/ports/runner_contract.py`, `contracts/ports/lead_contract.py`, `contracts/policies/model_policy.py`

## 1. 边界与职责

- `container.py` 装配端口和回调。`agy_relay` 经 AGY CLI 绑定分支会话，核验唤起与续接，经 `LeadPort` 返回 `LeadReply` 和用量。队长负责派工与验收。
- `worktree_occ` 管检出、锁、虚拟切片、候选合成与审计、验测和合流。`WorktreeOccPort` 提供 Git 事实、CoW 检出与报告归档。
- `bbx_job_host.py` 独立于 MCP stdio 托管作业。`codex_runner` 按 `TurnRequest → TurnResult` 执行，预检代理、隔离 `CODEX_HOME`、维护热池、验权、转发审批并回收临时目录。

## 2. 核心流与接缝

### 分支与委派

1. `bbx_branch` 冻结实例、基准、保护、目标、门禁和预算。变更升版，重建换实例。主控用 [lead](../../boxes/conductor/prompts/CODEX.md) 唤起队长。Plan 子支以 `--base` 绑定树干，`branch_goal` 优先于计划。
2. 队长用 `bbx_delegate open` 登记排他 `DelegationLease`，凭 `lock_header` 唤起副队长。守卫验父支、ID、代次和 `ACTIVE`。副队长禁再委派、合并或送审。
3. 终验前可 `shrink` 退还未动范围。`escalate`、委派级 `abort` 须确认停工才释锁。升级后凭 `frozen_draft_sha` 一次性 `takeover`，复核 `X`、保护并集、`R-pin` 和互斥。

### 派工与纯 Git 候选合成

1. `bbx_submit` 按 `request_id` 预扣，原参返原票，异参报 `REQUEST_CONFLICT`。`LeaseTicket`、`TicketBinding` 绑定请求、实例、批次、切片、租约、代次和尝试。每批一宿主，`handoff_camp` 登记 PID 后发 `GO`，逐片记 `host_released`。启动失败转 `ESCALATED`。
2. 非空 `SliceSpec.edits` 跳过模型和热池。否则打包计划、`prior_review`、根规则及 `base_sha` 的 `context_refs`，失败不扣次数。小文件和 `path:start-end` 内联，大文件或宽匹配给骨架，非文本列入 `omitted_non_text`。
3. `worker:readonly` 禁 Shell。`need_context` 仅填 `reads`（`path`、`start_line`、`end_line`，从 1 起含两端），沿用租约、代次和会话，不扣 `max_attempts`。补读尾行越界时钳至末行，空文件从第 1 行读仍钉入读集，缺文件仅返 `missing=true`。`worker_context` 限包量和轮次，超限报 `CONTEXT_ROUNDS_EXCEEDED`。
4. `completed` 仅填非空 `edits`，`blocked`、`failed` 两数组均空。内联与工兵编辑共用 [batch_edits](../../contracts/primitives/batch_edits.py)。`create` 新建，`edit` 锚点唯一、非空、互斥。`delete`、`rename` 支持非 UTF-8 普通文件。拒绝软链、gitlink、链式或互换重命名及空差异。
5. 宿主在内存编辑，写 blob 前限 `2 MiB`。`git commit-tree -p <base_sha>` 铸造候选，末行写 `Format: f3-pure-git`。独立审计模式、操作、源 OID、范围、保护和签名，重命名验双端。

### 等待与吸纳

1. `bbx_wait` 经 `wait_any` 先对账，再按 `planned_slices` 顺序取同一 `run_id` 全部就绪的 `SUBMITTED` 片组队。`local_verify` 逐片隔离验测，组验期间新就绪片归下组。
2. 锁内验读集，锁外按 `histogram` 顺序重放。中间树仅存对象库，不动引用。组终态按本组及同批已吸纳片的 `verify_cmd` 去重排序，锁外调用一次 `verify_many`，不阻塞其他批次。
3. 同提交多命令在单次 `verify_many` 内共用单提交模板，各用私有 CoW 副本，`max_parallel_verifies` 限并发。`.git` 仅含候选、树和文件。复核跟踪文件、索引和引用，允许未跟踪产物。成功日志报零测试且无执行证据才判空测。
4. 组验失败按 `(tree_oid, cmd)` 缓存成败，按命令字典序报首败。保序二分直接验明相邻前缀一过一败，先原子发布健康前缀。首败片在组前基线上单独重放一次归因，转 `ESCALATED`，后续片保持 `SUBMITTED`。
5. 复锁验实例、代次、租约、规约、保护、读集和尖端。单片写 `pending_landing`，多片写 `pending_f3_landing`（`mode="absorb_group"`、`lease_ids`、`group_verifies`），由 `publication_leases` 占位。单次 CAS 校验各源引用并推进分支，全组转 `ABSORBED`，逐片记 `join_verify`。
6. 首票附 `group_lease_ids` 和 `group_landed_oid`，续等直接返回同组余票。同支新批将已吸纳旧票标为已报。

`failure_attribution` 含 `failure_class`、`tree_oid`、`failed_cmd` 和 `contributing_slices`。源候选自验失败为 `local_candidate_failure`，同树同命令结果矛盾为 `nondeterministic_command`。组验在 `T_r` 上按字典序选取同批已吸纳片和健康前缀的首个失败门禁。若 `r = 1` 或隔离探针也破坏已吸纳片门禁，判 `regression_obligation`，贡献者为该组验命令的全部持有片及首败片。自身命令仅在推进后的基线上失败为 `interaction_failure`，前缀与首败片各自通过、合并失败为 `multi_candidate_interaction`。组验仅首败片自身命令失败、探针仅已吸纳片门禁失败时判 `inconclusive_attribution`，附 `probe_failure`。

`pending_f3_rebase` 记变基目标。`git merge-tree` 用唯一基点，干净非空则重铸复验。续接沿用读集，仅重绑消解路径。仅同模式普通 UTF-8 文本冲突交工兵 `rebase_conflicts`，其余报 `REBASE_NON_TEXT_CONFLICT`。`bbx_reverify` 复验原候选，编辑变更须重铸。

## 3. 状态与不变式

- [path_rules](../../contracts/primitives/path_rules.py) 用 `ScopeAtom` 表达排他写集 `X`，按 NFD + casefold 比较，覆盖未建路径。`dir/**` 仅授权后代文件。`protect` 不缩减占位。
- `ScopeLease.read_pins` 固定 `R-pin`。打包和补读另记 `dynamic_read_pins`，不改请求指纹。吸纳两检和合流重放均验两集。漂移片报 `API_PIN_DRIFT`，吸纳时升级，交接时隔离。
- 租约按 `ACTIVE → SUBMITTED → ABSORBED` 流转。冲突片转 `ESCALATED`。恢复验实例，禁止无租约启动或发布，改范围重查互斥。
- 续读登记 `{attempt_id}:ctx{n}`，清空 `turn_id` 再绑定新回合。入队、启动均验原池。子票未启动须单独举证。`bbx_abort` 按池、线程、回合、租约与代次核实全部子票据停止才转 `ABORTED`。无停止实证时 `UNKNOWN` 占位，禁止重派。
- `bbx_merge_branch` 验父子保护并集及绑定 `verified_sha`、契约版本的子支 `gate`。优先快进，分叉无重叠则二父合并，重叠须同步。`parent_after` 记父支落点。清理见[生命周期](../lifecycle.md)。

## 4. 策略与门禁归因

- [模型策略](../../model-policy.json)按角色解析。`F3_MAX_PARALLEL_SLOTS` 限单批并发，共享热池按 `max_active_turns`、`max_active_write_turns` 限总槽和写槽。排队取消不扣次数。
- `detach_sec` 内未确认停止则封存租约，清理占槽。滞留达 `stalled_detach_sec` 或槽满则暂停准入。仅未派发或确认停止才删除 CoW。
- 静检见 `check_model_policy.py`、`check_handoff_contracts.py`，契约见[租约](../../tests/contracts/test_lease_kernel.py)和[候选](../../tests/contracts/test_occ_candidates.py)。
