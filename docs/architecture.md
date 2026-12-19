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
  L2 -->|"bbx review"| Review["CoW 门禁与审查"]
  Review -.->|"审查回执 repo_head_sha"| L2
  L2 -.->|"交卷 verified_sha"| L1
```

## 2. 职责边界

| 模块 | 职责 | 限制 | 接口与依赖 |
| :--- | :--- | :--- | :--- |
| `vocab/` | 纯值 ID、布局常量、`BbxError` | 仅标准库，禁 I/O 与单盒枚举 | `ids.py` 统一 Git 引用与委派分隔符 `--dep-` |
| `contracts/` | 顶层仅 `__init__.py` 与四子包 | 禁黑盒依赖与可变全局状态 | 以下自底向上，仅向下依赖 |
| `contracts/primitives/` | 至少两个跨盒或跨层调用方共享 | 仅标准库、`vocab/` 与自身 | `json_strict`、`atomic_io`、`schema`、`path_rules` |
| `contracts/policies/` | 根目录三策略 Schema 与加载器 | 不裁决 | `guard_policy`、`model_policy`、`review_policy` |
| `contracts/ports/` | 六盒协议 | 控制面用冻结数据类 | `*Port` |
| `contracts/cli/` | 命令语法与 MCP 投影 | 不执行命令 | `cli_contract` |
| `boxes/security_guard/` | 按守卫契约签发 `TurnSandboxPolicy`，独占三态认证、槽 2 与 RPC 裁决、Git 围栏 | 不管账本与代理选路 | `SecurityGuardPort` |
| `boxes/worktree_occ/` | 工作树与锁、jj 切片、候选审计、验测合流、CoW 检出、Git 事实与报告归档 | 不裁决审查模式、不写全局遥测 | `WorktreeOccPort -> BranchReviewSnapshot` |
| `boxes/review_engine/` | 硬检、选模式、构造信封、裁决报告 | 不操作 Git | [ReviewPort](../contracts/ports/review_contract.py) |
| `boxes/agy_relay/` | 经 AGY CLI 绑定分支与通信会话，校验唤起或续接事件，记录回传用量 | 不代队长派工或裁决验收 | `LeadPort -> LeadReply` |
| `boxes/codex_runner/` | 回环代理预检、隔离 `CODEX_HOME`、热池、线程权限核验、临时目录回收与审批转发 | 不定策略与提示词 | `TurnRequest → TurnResult` |
| `boxes/fact_ledger/` | 追加私有事件、恢复残行、按 `preflight_event_id` 去重、维护会话指针与脱敏统计 | 不持 OCC 锁 | `FactLedgerPort.observer_snapshot` |
| `boxes/conductor/` | 主控规则、队长规程、计划核验、审查模板 | 禁 Python 与自动代答 | MCP 或 CLI |
| `boxes/observer_ui/` | 只读脱敏面板 | 禁写、Python 与私读存储 | `bbx status --observer` 或 `--pool` |
| `assembly/` · `scripts/checks/` | 装配、快照、切流与门禁 | 禁业务逻辑与测试特判 | 只读三件套 |

## 3. 运行时数据流

[CLI 契约](../contracts/cli/cli_contract.py) 的 17 个命令经 [MCP 桥](../assembly/bbx_mcp.py) 投影为 14 个工具。`lead`、`recast`、`gc` 仅供 CLI。成功回执须为严格 JSON 对象，超 `1 MiB` 仍验整包，保留裁决、票据身份与完整 `request_id`，失败置 `ok=False`、`evidence_incomplete=True`。

主控按[规程](../boxes/conductor/prompts/CODEX.md)用 `lead` 唤起队长。子支用 `--base` 绑定树干，可选送审。树干必审。

主队长在树干或 Plan 子支用 `bbx_delegate` 的 `open` 登记排他 `DelegationLease`，按 `lock_header` 唤起一层副队长。守卫核验父支、ID、代次和 `ACTIVE` 状态。副队长禁再委派、合并和送审。

终验前 `shrink` 可退租未动范围。`escalate` 和委派级 `abort` 确认工兵停止后撤权释锁。主队长仅合直属委派支，升级后可用 `takeover` 按 `frozen_draft_sha` 接收一次，须复核 `X`、保护并集、`R-pin` 和零重叠。

`bbx_merge_branch` 免确认，验父子 `protect` 并集及绑定 `verified_sha` 和契约版本的子支 `gate` 绿灯。优先快进，分叉且文件无交集时用 `git merge-tree` 二父合并，重叠须同步。`parent_after` 记录父支落点。

树干 `bbx_merge_main` 释放锁等待人工确认，再加锁复核快进。

`bbx_branch` 冻结实例、基准、保护范围、目标、门禁与预算。变更递增契约版本，重建轮换实例。子支同时指定 `goal` 与 `plan` 时，工兵与审查器均以 `branch_goal` 为准，`plan` 仅作背景。

`bbx_submit` 按 `request_id` 幂等登记，预扣额度、持久化票据并启动宿主。原参重试取原票，异参报 `REQUEST_CONFLICT`。票据绑定实例、批次、切片、`lease_id`、`generation`、`attempt_id` 与 `binding`。

[WorktreeOccPort](../contracts/ports/worktree_contract.py) 用 `TicketBinding` 与 `LeaseTicket` 绑定票据。`SubmitResult` 要求布尔 `replayed`、批内 `lease_id` 非空唯一、`generation >= 1`。`VerifyResult` 与 `MergeReceipt` 传验测与合并结果。`ObserverWorktreeStatus` 禁露 `instance_id`，`BranchWorktreeStatus` 向守卫提供活跃写范围。仅 CLI 展示的回执直传 `dict`。

`contracts.primitives.path_rules` 用 `ScopeAtom` 表达 `ScopeLease` 的排他写集 `X`，按 NFD + casefold 比较，含未建路径。允许全域 `**`、精确文件、字面目录子树（`dir/**` 仅授权后代文件）和末段通配（如 `tests/test_??.py`）。代表词判包含与严格缩圈，目录对齐后用 0-1 BFS 求最短冲突路径。

`protect` 只拒写，不从 `X` 扣除。提交钩子与审查预检共享保护匹配，先分词再对字面量做 NFD + casefold。`.git`、`.jj`、`.task-tmp` 禁写。软链目标须在授权内且未受保护。`R-pin` 冻结可选 `read_pins` 为 Git `(path, blob_oid)`，吸纳漂移报 `API_PIN_DRIFT`。

切片要求 `jj >= 0.48`，否则报 `JJ_VERSION_UNSUPPORTED`。OCC 按实例在仓外建 Git 与 jj 共址仓，同步基线后按批次、切片和代次用 `jj workspace add` 建区。

作业宿主独立于 MCP stdio。工兵用 `TurnResult.deliverables` 列全相对 `base_sha` 的改动。`completed` 清单非空，`blocked` 空清单不产候选。仅宿主按清单用临时索引与 `git commit-tree -p <base_sha>` 导出一次，持久化 `manifest_sha256` 与 `candidate_oid`。

`bbx_wait` 用 `wait_any` 有界等待（默认 240 秒），冻结分支尖端与读集，复核摘要、候选和范围，以 `git merge-tree` 构造合并候选。锁外在干净检出执行 `verify_cmd`，通过后重新加锁，复核实例、代次、租约、保护范围、读集与尖端，CAS 吸纳到 `child_wt` 并释放租约。工作树脏时报 `DIRTY_WORKTREE`。

`bbx_abort` 显式中止，按池实例、线程、轮次、租约与代次核实停止。宿主失联且停止未确认或共享池异常退出时，受影响作业进入 `UNKNOWN`，保留写占位，禁止重派和复用工作区。核验池端停止或外部绑定实证后方可解封。

`bbx_run`、`bbx_land_batch` 禁止无租约启动或发布，`bbx_update_spec` 改范围重查 `X` 互斥。`bbx_reverify` 复验已有候选。

`bbx_review` 核验 `child_wt` 洁净，锁定 `HEAD/base_ref`。命中 `protect` 并集或冲突标记即阻断，行尾空白仅提示。CoW 检出中 `gate` 失败报 `REVIEW_GATE_FAILED`，按日志路径归因，不重跑、不调用模型、不归档、不扣轮次。

`subbranch` 审子支三点差异。未审子支或委派成果（含 `takeover`）触发 `trunk_final` 审全案。子支均已审通过时，纯汇总树干也须用 `trunk_seam` 汇总子支 `assumptions` 和 `open_items`，核验父计划完整性、树干直提与跨支接缝。`incremental` 与 `gate_only_skip` 须连续回溯到语义审查，后者仅限已审通过后零交集同步 `main`。报告树外只读归档。仅基准漂移不扣修复轮次，每批至多 2 轮，每支至多 8 轮。

`bbx_exec` 用 `readonly` 探路、`cow` 排障，按 `repo_head_sha` 核对提交。工兵与审查器加载根 `AGENTS.md`。`bbx_status` 按版本、HEAD 与基准判定审查新鲜度。面板用 `bbx status <repo> --observer` 无锁只读 `WorktreeOccPort.observer_status` 与 `FactLedgerPort.observer_snapshot` 的脱敏结果，另用 `--pool` 查热池。

## 4. 全局架构红线

1. **四层单向依赖**。各盒仅导入标准库、`vocab/`、`contracts/` 与自身模块。总装调用与实现对齐公开 Port，对模型按 Codex 官方 Schema 交接，提示词消费信封控制位。
2. **安全守卫**。PAP 由 `guard-policy.json` 与 `contracts/policies/guard_policy.py` 定义，本地仅追加 `deny_roots`。PIP 提供身份、锁与 OCC 绑定。PDP 按角色和沙箱冻结凭证。PEP 包括宿主钩子、线程级 Seatbelt 与 RPC 审批。
   - 启动和恢复均核验权限档案与 `approvalsReviewer="user"`。Seatbelt 和 RPC 共用凭证，禁联网、读凭据、扩权。RPC 禁 `jj` 与推送。
   - `exec:readonly` 全只读。可写回合限 `cwd` 与独立 `turn_tmp`（`TMPDIR`），确认停止才回收。`worker:worktree`（含 `branch_jj`）与 `review:cow` 的 `.git` 只读、`.jj` 禁访，RPC 禁写 Git。仅 `exec:cow` 可在副本内写 Git。
   - 宿主 `preflight` 在独立 CoW 副本跑门禁，不受审查线程沙箱约束。审查按冻结的 `scope.diff_range` 取证。
   - 工兵与受限子代理只读 brain/，主控只读切片（含 `--out` 限制）。`PreToolUse` 拒绝空或损坏输入，`untrusted` 禁写和执行。主控 `update-spec` 走 `ask`，`merge-main` 等按[确认清单](../boxes/conductor/rules/WORKFLOWS.md)走 `force_ask`。Shell 嵌套超三层时主控须确认，工兵禁用。
3. **锁与候选审计**。共享 Git 目录仅按 `policy_lock → run_lock → slice_lock` 嵌套，仅锁元数据变更，调用模型或 `verify_cmd` 前释放。OCC 独立核验工作区绑定、候选 OID、提交身份、软链、写入及保护范围（含重命名两端），拒绝超过 `2 MiB` 的 blob。
4. **单指针只读快照与平滑交接**：入口经 `~/.gemini-codex-runs/releases/current` 指向 `chmod -R a-w` 快照；发布与回滚均须三件套、含 `agy_relay` 的六个运行盒及目标自带的三策略契约校验通过。切流前排空旧池与旧版 OCC 写操作，释放启动锁后冒烟。MCP 桥拒绝契约版本不匹配的调用。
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
