# 执行与并发控制

- Domain: execution-occ
- Owns: `boxes/worktree_occ/`, `boxes/codex_runner/`, `boxes/agy_relay/`, `assembly/bbx_job_host.py`, `assembly/container.py`
- Contracts: `contracts/ports/worktree_contract.py`, `contracts/ports/runner_contract.py`, `contracts/ports/lead_contract.py`, `contracts/policies/model_policy.py`

## 1. 边界与职责

- `container.py` 装配 Port 与回调。`agy_relay` 经 AGY CLI 绑定分支与通信会话，核验唤起或续接事件，经 `LeadPort` 返回 `LeadReply` 与用量，不代队长派工或验收。
- `worktree_occ` 管分支检出、锁、虚拟切片、候选合成与审计、验测和合流。`WorktreeOccPort` 提供 Git 事实、CoW 检出和报告归档，不选审查模式、不写全局遥测。
- `bbx_job_host.py` 独立于 MCP stdio 托管作业。`codex_runner` 预检回环代理、隔离 `CODEX_HOME`、维护热池、核验线程权限、转发审批并回收临时目录，按 `TurnRequest → TurnResult` 执行，不定策略或提示词。

## 2. 核心流与接缝

### 分支与委派

1. `bbx_branch` 冻结实例、基准、保护范围、目标、门禁与预算。变更递增契约版本，重建轮换实例。主控按[规程](../../boxes/conductor/prompts/CODEX.md)用 `lead` 唤起队长。Plan 子支用 `--base` 绑定树干，兼有目标和计划时以 `branch_goal` 为准，计划仅作背景。
2. 树干或 Plan 子支队长用 `bbx_delegate open` 登记排他 `DelegationLease`，凭 `lock_header` 唤起副队长。守卫核验父支、ID、代次与 `ACTIVE`。副队长禁止再委派、合并或送审。
3. 终验前 `shrink` 可退租未动范围。`escalate` 与委派级 `abort` 须确认工兵停止才撤权释锁。升级后主队长可凭 `frozen_draft_sha` 一次性 `takeover`，复核 `X`、保护并集、`R-pin` 与零重叠。

### 派工与纯 Git 候选合成

1. `bbx_submit` 按 `request_id` 预扣额度。原参返回原票，异参报 `REQUEST_CONFLICT`。`LeaseTicket` 与 `TicketBinding` 绑定请求、实例、批次、切片、租约、代次与尝试。每批一宿主，`handoff_camp` 登记共享 PID 后发 `GO`，逐片记 `host_released`。`SubmitResult.replayed` 为布尔值，批内租约 ID 非空唯一，代次为正整数。启动失败转 `ESCALATED`。
2. 非空 `SliceSpec.edits` 跳过模型和热池。否则限量打包计划、`prior_review`、根规则与冻结 `base_sha` 的 `context_refs`。失败按原票结算，不扣次数。小文件与 `path:start-end` 内联，大文件或宽匹配给符号骨架，行号从 1 起、含两端。非文本列入 `omitted_non_text`。
3. `worker:readonly` 禁用 Shell。`need_context` 返回 `edits=[]` 与非空 `reads`（`path`、`start_line`、`end_line`），同租约、代次和会话补读，不扣 `max_attempts`。`model-policy.json` 的 `worker_context` 限初始包、单文件、每轮条数与字节、累计字节和轮次，超限升级 `CONTEXT_ROUNDS_EXCEEDED`。
4. `completed` 返回 `reads=[]` 与非空 `edits`，`blocked` 与 `failed` 两数组均空。两种编辑来源共用 [batch_edits](../../contracts/primitives/batch_edits.py)。`create` 显式新建，`edit` 用唯一非空且互不重叠的基线锚点。`delete` 与 `rename` 可原样处理非 UTF-8 普通文件。拒绝软链、gitlink、链式或互换重命名及空差异。
5. 宿主在内存应用编辑，写 blob 前限 `2 MiB`，以 `git commit-tree -p <base_sha>` 铸造候选，正文末行写 `Format: f3-pure-git`。审计从基线与候选独立核验 `old_mode`、`new_mode`、`op`、`source_oid`、范围、保护与签名，重命名检查双端。

### 等待与吸纳

1. `bbx_wait` 调用 `wait_any`，可限 `lease_ids`，默认 `DEFAULT_WAIT_TIMEOUT_SEC`。超时、断连可续等。
2. 先验 OID、摘要、范围。`local_verify` 验切片，`join_verify` 验合流。`pending_f3_rebase` 记变基目标。`git merge-tree` 用唯一基点与 `histogram`，重建清单复审，干净非空则重铸复验。重放、续接沿用读集，仅重绑消解路径。仅同模式普通 UTF-8 文本冲突交工兵 `rebase_conflicts`，其余升级 `REBASE_NON_TEXT_CONFLICT`。
3. 锁外执行 `verify_cmd`。同提交多命令在单次 `verify_many` 内共用单提交模板，各用私有 CoW 副本，`max_parallel_verifies` 限并发。`.git` 仅含候选及其树和文件，分离 `HEAD` 与索引锚定候选。复核跟踪文件、索引与引用，允许未跟踪产物。成功日志报零测试且无执行证据才判空测。
4. 同次合流按 `(tip, cmd)` 缓存成败，按命令字典序报首败。复锁核验实例、代次、租约、规约、保护、读集与尖端，CAS 吸纳到 `child_wt` 后释租。脏树报 `DIRTY_WORKTREE`。`bbx_reverify` 复验原候选，内联编辑变更须重铸。

## 3. 状态与不变式

- [path_rules](../../contracts/primitives/path_rules.py) 用 `ScopeAtom` 表达 `ScopeLease` 的排他写集 `X`，按 NFD + casefold 比较，覆盖未建路径。允许 `**`、精确文件、字面目录子树（`dir/**` 仅授权后代文件）和末段通配。代表词判包含与严格缩圈，目录对齐后用 0-1 BFS 求最短冲突路径。
- `protect` 不从 `X` 扣除。`ScopeLease.read_pins` 固定静态 `R-pin`。打包与补读的 `(path, blob_oid)` 另记在尝试的 `dynamic_read_pins`，不改请求指纹。吸纳两检与合流逐片重放同验两集。漂移报 `API_PIN_DRIFT`，吸纳转 `ESCALATED`，交接隔离漂移片。
- 租约正常流转为 `ACTIVE → SUBMITTED → ABSORBED`。合并冲突或验测失败转 `ESCALATED`，交队长处置。恢复须核对实例。`bbx_run`、`bbx_land_batch` 禁止无租约启动或发布，`bbx_update_spec` 改范围重查互斥。
- 续读登记 `{attempt_id}:ctx{n}`，清空 `turn_id` 再绑定新回合。入队、启动均验原池。子票未启动须单独举证。`bbx_abort` 按池、线程、回合、租约与代次核实全部子票据停止才转 `ABORTED`。无停止实证时 `UNKNOWN` 占位，禁止重派。
- `bbx_merge_branch` 免人工确认，主队长仅合直属委派支。合流验父子保护并集和绑定 `verified_sha`、契约版本的子支 `gate` 绿灯。优先快进，分叉且文件零交集时用 `git merge-tree` 二父合并，重叠须同步。`parent_after` 记录父支落点，只记 Git 事实。
- `merge-main --cleanup` 自清树干与已合子支的干净底稿。`bbx gc` 巡检见[生命周期](../lifecycle.md)。

## 4. 策略与门禁归因

- [模型策略](../../model-policy.json)按角色解析。单批并发受 `F3_MAX_PARALLEL_SLOTS` 限制。各分支共享热池，`max_active_turns` 限总槽，`max_active_write_turns` 按工兵角色限写槽。`max_threads` 与 `max_depth` 限子代理。排队取消不扣次数，准入后按档执行活性超时。
- `detach_sec` 内未确认停止仅封存本租约，后台清理占槽。滞留达 `stalled_detach_sec` 或槽满则暂停准入，健康回合结束后回收进程组。CoW 仅在未派发或确认停止时用 `mark_stopped()` 删除。
- 静检见 `check_model_policy.py` 与 `check_handoff_contracts.py`。契约测试见 [队长通信](../../tests/contracts/test_agy_relay.py)、[运行器](../../tests/contracts/test_codex_runner_turns.py)、[租约](../../tests/contracts/test_lease_kernel.py) 与 [候选](../../tests/contracts/test_occ_candidates.py)。
