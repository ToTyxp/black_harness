# 执行与并发控制

- Domain: execution-occ
- Owns: `boxes/worktree_occ/`, `boxes/codex_runner/`, `boxes/agy_relay/`, `assembly/bbx_job_host.py`, `assembly/container.py`
- Contracts: `contracts/ports/worktree_contract.py`, `contracts/ports/runner_contract.py`, `contracts/ports/lead_contract.py`, `contracts/policies/model_policy.py`

## 1. 边界与职责

- `container.py` 装配 Port 与回调。`agy_relay` 经 AGY CLI 绑定分支与通信会话，核验唤起或续接事件，经 `LeadPort` 返回 `LeadReply` 与用量，不代队长派工或验收。
- `worktree_occ` 管工作树、锁、jj 切片、候选审计、验测与合流。`WorktreeOccPort` 提供 Git 事实、CoW 检出和报告归档，不选审查模式、不写全局遥测。
- `bbx_job_host.py` 独立于 MCP stdio 托管作业。`codex_runner` 预检回环代理、隔离 `CODEX_HOME`、维护热池、核验线程权限、转发审批并回收临时目录，按 `TurnRequest → TurnResult` 执行，不定策略或提示词。

## 2. 核心流与接缝

### 分支与委派

1. `bbx_branch` 冻结实例、基准、保护范围、目标、门禁与预算。变更递增契约版本，重建轮换实例。主控按[规程](../../boxes/conductor/prompts/CODEX.md)用 `lead` 唤起队长。Plan 子支用 `--base` 绑定树干，兼有目标和计划时以 `branch_goal` 为准，计划仅作背景。
2. 树干或 Plan 子支队长用 `bbx_delegate open` 登记排他 `DelegationLease`，凭 `lock_header` 唤起一层副队长。守卫核验父支、ID、代次与 `ACTIVE`。副队长禁止再委派、合并或送审。
3. 终验前 `shrink` 可退租未动范围。`escalate` 与委派级 `abort` 须确认工兵停止才撤权释锁。升级后主队长可凭 `frozen_draft_sha` 一次性 `takeover`，复核 `X`、保护并集、`R-pin` 与零重叠。

### 派工与候选导出

1. `bbx_submit` 按 `request_id` 幂等登记，预扣额度、持久化票据。每批一个宿主，`handoff_camp` 登记共享 PID 后才发 `GO`，按写槽并发，逐片记 `host_released`。启动失败转 `ESCALATED`，恢复时补建工作区。原参重试取原票，异参报 `REQUEST_CONFLICT`。`LeaseTicket` 与 `TicketBinding` 绑定请求、实例、批次、切片、`lease_id`、`generation` 与 `attempt_id`。`SubmitResult` 要求 `replayed` 为布尔值，批内租约 ID 非空唯一，代次为正整数。
2. jj 最低版本见 [MIN_JJ_VERSION](../../vocab/protocol.py)，不满足时报 `JJ_VERSION_UNSUPPORTED`，禁止回退到纯 Git。OCC 在仓外按实例建 Git 与 jj 共址仓，同步基线后按批次、切片、代次用 `jj workspace add` 建区。
3. `bbx_submit` 和 `bbx_run` 单轮执行，队长据回执续跑。工兵读根 `AGENTS.md`，只编辑和跑聚焦检查，不暂存、提交或操作 jj。`TurnResult.deliverables` 列全相对 `base_sha` 的改动。路径相对仓根，仅重命名填 `from_path`，否则填 `null`。
4. `completed` 清单非空，`blocked` 空清单不产候选。宿主用临时索引只导出清单项，执行一次 `git commit-tree -p <base_sha>`，保存 `manifest_sha256` 与 `candidate_oid`。

### 等待与吸纳

1. `bbx_wait` 用 `wait_any` 限时等任一未处置租约，可用 `lease_ids` 限定范围。默认时限见 `worktree_contract.py` 的 `DEFAULT_WAIT_TIMEOUT_SEC`。超时不取消作业，断连可凭租约续等。
2. OCC 冻结尖端与读集，核验摘要、工作区绑定、候选 OID、提交身份和范围，用 `git merge-tree` 构造合并候选。
3. 锁外在独立临时检出执行 `verify_cmd`。私有 `.git` 仅含候选提交及其树和文件对象，分离的 `HEAD` 与索引锚定候选。门禁结束后复核跟踪文件、索引与引用，允许未跟踪的构建产物。只有成功日志明确报告零测试且没有执行测试的正证据才判空测。通过后重新加锁，复核实例、代次、租约、切片规约、当前保护、读集和尖端，CAS 吸纳到 `child_wt` 并释放租约。脏树报 `DIRTY_WORKTREE`。`bbx_reverify` 复验已有候选。

## 3. 状态与不变式

- [path_rules](../../contracts/primitives/path_rules.py) 用 `ScopeAtom` 表达 `ScopeLease` 的排他写集 `X`，按 NFD + casefold 比较，覆盖未建路径。允许 `**`、精确文件、字面目录子树（`dir/**` 仅授权后代文件）和末段通配。代表词判包含与严格缩圈，目录对齐后用 0-1 BFS 求最短冲突路径。
- `protect` 不从 `X` 扣除。审计含重命名两端，软链目标须获授权且未受保护，拒绝超过 `guard-policy.json` 中 `limits.max_blob_bytes` 的 blob。`R-pin` 将可选 `read_pins` 冻结为 Git `(path, blob_oid)`，吸纳时漂移报 `API_PIN_DRIFT`。
- 租约正常流转为 `ACTIVE → SUBMITTED → ABSORBED`。合并冲突或验测失败转 `ESCALATED`，交队长处置。恢复须核对实例。`bbx_run`、`bbx_land_batch` 禁止无租约启动或发布，`bbx_update_spec` 改范围重查互斥。
- `bbx_abort` 按池实例、线程、轮次、租约与代次核实停止，确认中止后转 `ABORTED`。宿主失联未确认停止或共享池异常退出时，受影响作业转 `UNKNOWN`，保留占位，禁止重派或复用工作区，须池端停止证明或外部绑定实证才解封。
- `bbx_merge_branch` 免人工确认，主队长仅合直属委派支。合流验父子保护并集和绑定 `verified_sha`、契约版本的子支 `gate` 绿灯。优先快进，分叉且文件零交集时用 `git merge-tree` 二父合并，重叠须同步。`parent_after` 记录父支落点，合流只记录 Git 事实。
- `merge-main --cleanup` 自清树干与已合子支的干净底稿。`bbx gc` 巡检见[生命周期](../lifecycle.md)。

## 4. 策略与门禁归因

- [model-policy.json](../../model-policy.json) 由 `model_policy` 按角色与模型目录解析，查线程设置核验。所有分支与委派共享单热池，`pool` 的 `max_active_turns` 与 `max_active_write_turns` 分别限总槽和写槽，`max_threads` 与 `max_depth` 限单回合子代理线程数与深度。写槽满时审查和探路可用剩余总槽。排队取消不扣工兵次数，准入后按档执行活性超时。
- `detach_sec` 内未确认停止仅封存本租约，后台清理占槽。滞留达 `stalled_detach_sec` 或槽满则暂停准入，健康回合结束后回收进程组。CoW 仅在未派发或确认停止时用 `mark_stopped()` 删除。
- 静检见 `check_model_policy.py` 与 `check_handoff_contracts.py`。契约测试见 [队长通信](../../tests/contracts/test_agy_relay.py)、[运行器](../../tests/contracts/test_codex_runner_turns.py)、[租约](../../tests/contracts/test_lease_kernel.py) 与 [候选](../../tests/contracts/test_occ_candidates.py)。
