# ARCHITECTURE — BBX V10 四层多黑盒协同总图

## 1. 拓扑与协同

```mermaid
flowchart LR
  Vocab["vocab/<br/>纯值 ID 与 BbxError"] <-- Contracts["contracts/<br/>能力与账本契约 IR"]
  Contracts <-- Boxes["boxes/<br/>互不可见黑盒群"]
  Boxes <-- Assembly["assembly/<br/>唯一总装根与快照构建器"]
  Assembly -->|"publish-release.sh 原子替换"| Current["releases/current<br/>只读快照 (chmod a-w)"]
  Current --> RT["bbx-runtime<br/>无头 CLI + Stdio MCP + 分槽钩子 + Git 钩子"]
  Current --> CD["bbx-conductor<br/>0 行 Python 规则与审查模板"]
  Current --> OB["bbx-observer · 只读 sidecar_sdk 面板"]
```

```mermaid
flowchart TB
  L1["main · 主控 AGY / Codex"]
  L2["child_wt · feat/&lt;slug&gt; · bbx-squad-lead"]
  L3["jj wt-&lt;slice_id&gt; · Codex 工兵"]
  L1 -->|"bbx branch → 分支锁"| L2
  L2 -->|"bbx_delegate open"| Deputy["bbx-deputy-lead"]
  Deputy -.->|"退租、交卷或升级"| L2
  Deputy -->|"bbx_submit / bbx_wait"| Host
  L2 -->|"bbx_submit"| Host["作业宿主"]
  Host -->|"启动"| L3
  L3 -.->|"deliverables"| Host
  Host -.->|"candidate_oid · bbx_wait"| L2
  L2 -->|"bbx_abort 中止或解封"| OCC["租约管理"]
  L2 -->|"仅树干 bbx review"| Review["CoW 门禁与审查"]
  Review -.->|"审查回执 repo_head_sha"| L2
  L2 -.->|"交卷 verified_sha"| L1
```

## 2. 职责边界

| 模块 | 职责 | 限制 | 接口与依赖 |
| :--- | :--- | :--- | :--- |
| `vocab/` | 纯值 ID、布局常量、`BbxError` | 仅标准库，禁 I/O 与单盒枚举 | `ids.py` 统一 Git 引用与委派分隔符 `--dep-` |
| `contracts/` | 顶层仅 `__init__.py` 与四子包 | 禁黑盒依赖与可变全局状态 | 以下自底向上，仅向下依赖 |
| `contracts/primitives/` | 至少两个跨盒或跨层方共享 | 仅标准库、`vocab/` 与自身 | `json_strict`、`atomic_io`、`schema`、`path_rules`、`runtime_env`、`source_metrics` |
| `contracts/policies/` | 根目录三策略 Schema 与加载器 | 不裁决 | `guard_policy`、`model_policy`、`review_policy` |
| `contracts/ports/` | 六盒协议 | 控制面用冻结数据类 | `*Port` |
| `contracts/cli/` | 命令语法与 MCP 投影 | 不执行命令 | `cli_contract` |
| `boxes/security_guard/` | 按守卫契约签发 `TurnSandboxPolicy`，独占四态认证、槽 2 与 RPC 裁决、Git 围栏 | 不管账本与代理选路 | `SecurityGuardPort` |
| `boxes/worktree_occ/` | 工作树与锁、jj 切片、候选审计、验测合流、CoW 检出、Git 事实与报告归档 | 不裁决审查模式、不写全局遥测 | `WorktreeOccPort -> BranchReviewSnapshot` |
| `boxes/review_engine/` | 硬检、选模式、构造信封、裁决报告 | 不操作 Git | [ReviewPort](../contracts/ports/review_contract.py) |
| `boxes/agy_relay/` | 经 AGY CLI 绑定分支与通信会话，校验唤起或续接事件，记录回传用量 | 不代队长派工或裁决验收 | `LeadPort -> LeadReply` |
| `boxes/codex_runner/` | 回环代理预检、隔离 `CODEX_HOME`、热池、线程权限核验、临时目录回收与审批转发 | 不定策略与提示词 | `TurnRequest → TurnResult` |
| `boxes/fact_ledger/` | 追加私有事件、恢复残行、按 `preflight_event_id` 去重、维护会话指针与脱敏统计 | 不持 OCC 锁 | `FactLedgerPort.observer_snapshot` |
| `boxes/conductor/` | 主控规则、队长规程、计划核验、审查模板 | 禁 Python 与自动代答 | MCP 或 CLI |
| `boxes/observer_ui/` | 只读脱敏面板 | 禁写、Python 与私读存储 | `bbx status --observer` 或 `--pool` |
| `assembly/` · `scripts/checks/` | 装配、快照、切流与门禁 | 禁业务逻辑与测试特判 | 只读三件套 |

## 3. 运行时数据流

[CLI](../contracts/cli/cli_contract.py) 17 命令中除 `lead`、`recast`、`gc` 外均投影为 [MCP 工具](../assembly/bbx_mcp.py)。CLI 输出完整严格 JSON。MCP 生产者用 `receipt_contract` 限制回执至 `1 MiB`，裁决、票据或完整 `request_id` 等证据装不下时置 `ok=False`、`evidence_incomplete=True`。桥整包拒绝超限帧。

`runtime_env` 解析宿主环境并清理 Git 环境。三策略 JSON 管阈值，`vocab/protocol.py` 管协议常量与磁盘布局。

`model-policy.json` 的 `pool` 控制单热池准入。所有分支与委派共享 16 个回合槽位（`max_active_turns`），其中写工兵最多占 12 个（`max_active_write_turns`）。写槽满时审查和探路仍可使用空余槽位。排队取消不扣工兵次数，获准后才起算 `turn_sec`。单回合的子代理线程上限为 12（`max_threads`），深度为 1（`max_depth`）。

主控按[规程](../boxes/conductor/prompts/CODEX.md)用 `lead` 唤起队长。子支用 `--base` 绑定树干，凭聚焦确定性 `gate` 交卷，合流只记录 Git 事实。

树干或 Plan 子支队长用 `bbx_delegate open` 登记排他 `DelegationLease`，按 `lock_header` 唤起一层副队长。守卫核验父支、ID、代次和 `ACTIVE` 状态。副队长禁再委派、合并和送审。

终验前 `shrink` 可退租未动范围。`escalate` 和委派级 `abort` 确认工兵停止后撤权释锁。主队长仅合直属委派支，升级后可用 `takeover` 按 `frozen_draft_sha` 接收一次，须复核 `X`、保护并集、`R-pin` 和零重叠。

`bbx_merge_branch` 免确认，验父子 `protect` 并集及绑定 `verified_sha` 和契约版本的子支 `gate` 绿灯。优先快进，分叉且文件无交集时用 `git merge-tree` 二父合并，重叠须同步。`parent_after` 记录父支落点。

`bbx_merge_main` 锁外等确认，锁内复核快进。

`bbx_branch` 冻结实例、基准、保护范围、目标、门禁与预算。变更递增契约版本，重建轮换实例。子支兼有 `goal` 和 `plan` 时，派工以 `branch_goal` 为准，计划仅作背景。

`bbx_submit` 按 `request_id` 幂等登记，预扣额度、持久化票据并启动宿主。原参重试取原票，异参报 `REQUEST_CONFLICT`。票据绑定实例、批次、切片、`lease_id`、`generation`、`attempt_id` 与 `binding`。

[WorktreeOccPort](../contracts/ports/worktree_contract.py) 用 `TicketBinding` 与 `LeaseTicket` 绑定票据。`SubmitResult` 要求布尔 `replayed`、批内 `lease_id` 非空唯一、`generation >= 1`。`ObserverWorktreeStatus` 禁露 `instance_id`，`BranchWorktreeStatus` 向守卫提供活跃写范围。

`contracts.primitives.path_rules` 用 `ScopeAtom` 表达 `ScopeLease` 的排他写集 `X`，按 NFD + casefold 比较，含未建路径。允许全域 `**`、精确文件、字面目录子树（`dir/**` 仅授权后代文件）和末段通配（如 `tests/test_??.py`）。代表词判包含与严格缩圈，目录对齐后用 0-1 BFS 求最短冲突路径。

`protect` 只拒写，不从 `X` 扣除。提交钩子与审查预检共享保护匹配，先分词再对字面量做 NFD + casefold。`.git`、`.jj`、`.task-tmp` 禁写。软链目标须在授权内且未受保护。`R-pin` 冻结可选 `read_pins` 为 Git `(path, blob_oid)`，吸纳漂移报 `API_PIN_DRIFT`。

切片要求 `jj >= 0.48`，否则报 `JJ_VERSION_UNSUPPORTED`。OCC 按实例在仓外建 Git 与 jj 共址仓，同步基线后按批次、切片和代次用 `jj workspace add` 建区。

宿主独立于 MCP stdio。`bbx_run`、`bbx_submit` 单轮执行，队长据回执续跑。`TurnResult.deliverables` 列全相对 `base_sha` 的改动。`completed` 清单非空，`blocked` 空清单不产候选。宿主用临时索引按清单执行 `git commit-tree -p <base_sha>` 一次，存 `manifest_sha256` 与 `candidate_oid`。

`bbx_wait` 用 `wait_any` 有界等待（默认 240 秒），冻结分支尖端与读集，复核摘要、候选和范围，以 `git merge-tree` 构造合并候选。锁外在干净检出执行 `verify_cmd`，通过后重新加锁，复核实例、代次、租约、保护范围、读集与尖端，CAS 吸纳到 `child_wt` 并释放租约。工作树脏时报 `DIRTY_WORKTREE`。

`bbx_abort` 显式中止，按池实例、线程、轮次、租约与代次核实停止。宿主失联且停止未确认或共享池异常退出时，受影响作业进入 `UNKNOWN`，保留写占位，禁止重派和复用工作区。核验池端停止或外部绑定实证后方可解封。

`bbx_run`、`bbx_land_batch` 禁止无租约启动或发布，`bbx_update_spec` 改范围重查 `X` 互斥。`bbx_reverify` 复验已有候选。

OCC 开审、审查引擎接收快照与 OCC 归档均要求 `base_ref == refs/heads/main`。Plan 子支开审报 `SUBBRANCH_REVIEW_DISALLOWED`，不建 CoW 检出、不跑门禁、不调用模型、不归档。

`bbx_review` 核验 `child_wt` 洁净，锁定 `HEAD/base_ref`。命中 `protect` 并集或冲突标记即阻断，行尾空白仅提示。CoW 检出中 `gate` 失败报 `REVIEW_GATE_FAILED`，按日志路径归因，不重跑、不调用模型、不归档、不扣轮次。

审查引擎按 `review-policy.json` 选模。`trunk_final` 对照一手计划（无计划时用冻结的 `branch_goal`）逐项核验树干直提、子支与委派成果、跨支接缝和无人认领项。目标不变、SHA 与合流链连续可证且全审覆盖全部落点时，`incremental` 复核问题与增量。同一 SHA 新增合流也须全审。

整树审查通过且意图对齐后，运行时若证明本次仅零交集同步 `main`，可用 `gate_only_skip` 省去模型，仍须通过 CoW `make check`。报告树外只读归档。仅基准漂移不扣修复轮次，每批至多 2 轮，每支至多 8 轮。

`bbx_exec` 用 `readonly` 探路、`cow` 排障，按 `repo_head_sha` 核对提交。工兵与审查器加载根 `AGENTS.md`。`bbx_status` 按版本、HEAD 与基准判审查新鲜度。面板用 `--observer` 无锁读脱敏状态，`--pool` 查热池。`observer_contract` 单源生成面板 ES 模块，生产者按 `ShortText` 限制目标与范围摘要。

## 4. 全局架构红线

1. **四层单向依赖**。各盒仅导入标准库、`vocab/`、`contracts/` 与自身模块。总装调用与实现对齐公开 Port，对模型按 Codex 官方 Schema 交接，提示词消费信封控制位。
2. **安全守卫**。PAP 由 `guard-policy.json` 与 `contracts/policies/guard_policy.py` 定义，本地仅追加 `deny_roots`。PIP 提供身份、锁与 OCC 绑定。PDP 按角色和沙箱冻结凭证。PEP 包括宿主钩子、线程级 Seatbelt 与 RPC 审批。
   - 启动和恢复均核验权限档案与 `approvalsReviewer="user"`。Seatbelt 和 RPC 共用凭证，禁联网、读凭据、扩权。RPC 禁 `jj` 与推送。
   - `exec:readonly` 全只读。可写回合限 `cwd` 与独立 `turn_tmp`（`TMPDIR`），确认停止才回收。`worker:worktree`（含 `branch_jj`）与 `review:cow` 的 `.git` 只读、`.jj` 禁访，RPC 禁写 Git。仅 `exec:cow` 可在副本内写 Git。
   - 宿主 `preflight` 在独立 CoW 副本跑门禁，不受审查线程沙箱约束。审查按冻结的 `scope.diff_range` 取证。
   - 工兵与受限子代理只读 `brain/<cid>` 中明确引用的工件。PDP 按 `guard-policy.json` 的 `paths.non_coordinator_denied_subpaths` 拒绝非主控访问含连续路径段 `.system_generated/logs` 的路径。主控可读会话日志，队长与副队长可读自身 `.system_generated/steps` 截断回执。池级 Seatbelt 不枚举会话目录。
   - 主控只读切片（含 `--out` 限制）。`PreToolUse` 拒绝空或损坏输入，按四态（`coordinator` / `locked` / `subagent` / `untrusted`）裁决：合法无锁宿主子代理（`subagent`）可读写常规文件与工件、执行非高危命令、嵌套派发非 BBX 子代理并仅调用 `host_subagent_bbx` 只读命令，仍禁碰凭据、切片写与 BBX 编排代理；主控启动 `bbx-squad-lead` 须带合法锁头；坏锁与异常会话归 `untrusted` 禁写和执行。主控与宿主子代理触发 `merge-main` 等高危命令按[确认清单](../boxes/conductor/rules/WORKFLOWS.md)走 `force_ask`，主控 `update-spec` 走 `ask`。Shell 嵌套超三层时非工兵须确认，工兵禁用。
3. **锁与候选审计**。共享 Git 目录仅按 `policy_lock → run_lock → slice_lock` 嵌套，仅锁元数据变更，调用模型或 `verify_cmd` 前释放。OCC 独立核验工作区绑定、候选 OID、提交身份、软链、写入及保护范围（含重命名两端），拒绝超过 `2 MiB` 的 blob。
4. **单指针只读快照与平滑交接**：`~/.gemini-codex-runs/releases/current` 指向 `chmod -R a-w` 快照；发布与回滚均须校验三件套、六运行盒及目标三策略契约。切流前排空旧池与旧版 OCC 写操作，释放启动锁后冒烟。MCP 桥拒绝契约版本不匹配的调用。
5. **分支锁**。锁绑定队长仓库、分支与保护范围。派工、恢复及写 `child_wt` 取锁与快照保护并集。恢复核对实例，合流复核切片规约与当前快照保护。审查输出留在树外。
6. **分支交付**。守卫静态校验 `verify_cmd` 与 `gate`。开审、归档与合入均要求零开放租约（`ACTIVE`、`SUBMITTED`、`UNKNOWN`）。`lead` 按 `base_ref` 分流。子支验实例、版本、零租约、工作树洁净与 `verified_sha == HEAD`。树干交卷和合入 `main` 须新鲜 `PASS`、`intent_aligned == true` 且 `reviewed_sha == verified_sha == HEAD`。同步用 `git merge --no-edit <base>`，上游触及保护项时交回主控。

## 5. 策略归因

| PAP 策略 | PIP 事实 | PDP 裁决 | PEP 执行与归因 | 防漂移检查 |
| :--- | :--- | :--- | :--- | :--- |
| `model-policy.json` 选模与预算 | 角色、模型目录 | `model_policy` | 查线程设置 | `check_model_policy.py` |
| `review-policy.json` 模式与判决 | 快照、门禁、历史报告 | `review_engine` | 查 OCC 审查回执 | `check_review_ssot.py` |
| `guard-policy.json` 路径与权限 | 身份、锁、工作区 | `security_guard` | 查 `policy_id`、钩子 `rule` 与 RPC `denial_rules` | `check_guard_ssot.py` |
| `repo-layout.json` 布局 | 路径 | 允许清单 | 静态报越界路径 | `check_repo_layout.py` |
| `doc-budgets.json` 预算 | 行数、词数 | 文件上限 | 静态报超限计数 | `check_docs_and_notes.py` |
