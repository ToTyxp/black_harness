# ARCHITECTURE — BBX V10 四层多黑盒协同总图

## 1. 全局拓扑、三层 1:1 协同模型与切流数据流

```mermaid
flowchart LR
  Vocab["vocab/<br/>纯值 ID 与 BbxError"] <-- Contracts["contracts/<br/>能力与账本契约 IR"]
  Contracts <-- Boxes["boxes/<br/>互不可见黑盒群"]
  Boxes <-- Assembly["assembly/<br/>唯一总装根与快照构建器"]
  Assembly -->|"publish-release.sh 原子替换"| Current["releases/current<br/>只读快照 (chmod a-w)"]
  Current --> RT["bbx-runtime<br/>无头 CLI + Stdio MCP + 分槽钩子 + Git 钩子"]
  Current --> CD["bbx-conductor<br/>0 行 Python 规则与审查模板"]
  Current --> OB["bbx-observer<br/>纯只读 sidecar_sdk 运行态与账本面板"]
```

```mermaid
flowchart TB
  L1["Layer 1 · main 主仓 ↔ 主控 AGY / Codex<br/>规划 · 1 轮原地小改/显式直改 · 并发派队长 · 验收与 merge-main 人工确认"]
  L2["Layer 2 · child_wt (每个 feat/&lt;slug&gt;) ↔ 分支队长 bbx-squad-lead<br/>探路 · 多波派工与恢复 · 整合 · 同步基准 · 分支交卷"]
  L3["Layer 3 · jj 工作区 wt-&lt;slice_id&gt; ↔ Codex 工兵<br/>编辑文件与聚焦检查"]
  L1 -->|"bbx branch → 分支锁"| L2
  L2 -->|"bbx_submit → 租约与票据"| Host["独立作业宿主"]
  Host -->|"启动"| L3
  L3 -.->|"deliverables"| Host
  Host -.->|"候选 OID → bbx_wait 复核、验测与吸纳"| L2
  L2 -->|"bbx_abort 中止或解封"| OCC["租约管理"]
  L2 -->|"bbx review（树干必审，子支可选）"| Review["独立 CoW 审查副本<br/>先实跑门禁 · 按需做意图与代码审查"]
  Review -.->|"审查回执 repo_head_sha"| L2
  L2 -.->|"交卷 verified_sha（树干须等于 reviewed_sha）"| L1
```

## 2. 黑盒与总装职责边界表

| 模块路径 | 一句话只管什么 | 明确不管什么 | 上游 -> 下游 |
| :--- | :--- | :--- | :--- |
| `vocab/` | 强类型 ID、工作树布局常量与 `BbxError` | 仅用标准库，禁 I/O 和单盒私有枚举 | 契约与总装共享纯值 |
| `contracts/` | 定义能力、账本与回调协议 | 禁导入黑盒或持有可变全局状态 | 总装与各盒共享契约 |
| `boxes/security_guard/` | 按守卫契约签发 `TurnSandboxPolicy`，独占三态认证、槽 2 与 RPC 裁决、Git 围栏 | 不管账本与代理选路 | `SecurityGuardPort` |
| `boxes/worktree_occ/` | 工作树与锁、jj 切片、候选审计、验测合流、CoW 检出、Git 事实与报告归档 | 不裁决审查模式、不写全局遥测 | `WorktreeOccPort -> BranchReviewSnapshot` |
| `boxes/review_engine/` | 审查 2.0 唯一审查真源，按 [review-policy.json](../review-policy.json) 硬检、选模式、构造信封并裁决报告 | 不直接操作 Git | [ReviewPort](../contracts/review_contract.py) |
| `boxes/agy_relay/` | 经 AGY CLI 绑定分支与通信会话，校验唤起或续接事件，记录回传用量 | 不代队长派工或裁决验收 | `LeadPort -> LeadReply` |
| `boxes/codex_runner/` | 回环代理预检、隔离 `CODEX_HOME`、热池、线程权限核验、临时目录回收与审批转发 | 不定策略与提示词 | `TurnRequest → TurnResult` |
| `boxes/fact_ledger/` | 管理 `0700/0600` 每日追加事件账本 `events/*.jsonl`、尾部残行恢复、`preflight_event_id` 去重、本地会话指针与脱敏统计摘要 | 不介入仓内 OCC 事务锁、不耦合内部邮件发信或常驻守护进程 | `钩子与 CLI 事件 -> 本地私有账本供仓外工具无锁直读` |
| `boxes/conductor/` | 主控规则、队长规程、计划核验、审查模板 | 纯声明包，禁止 Python 和自动代答 | 宿主调用 MCP 或 CLI |
| `boxes/observer_ui/` | 通过 `sidecar_sdk` 只读展示吞吐、活跃工兵、合流与事件 | 禁写接口、架构图谱和私有会话扫描 | 只读账本与 `bbx status --pool` |
| `assembly/` · `scripts/checks/` | 依赖注入、只读快照、原子切流、静态围栏 | 禁业务逻辑与测试特判 | 四层主干 → 只读三件套 |

## 3. 运行时入口、异步派工与只读观测

`bbx-runtime` 的 [CLI 契约](../contracts/cli_contract.py) 11.0 定义 16 个子命令。[无状态 Stdio MCP 桥](../assembly/bbx_mcp.py) 据此派生 13 个工具。`lead`、`recast` 与 `gc` 仅经 CLI 暴露。

主控按[规程](../boxes/conductor/prompts/CODEX.md)用 `lead` 经 AGY 唤起队长。方案 A 下，子支 `feat/<plan>--<sub>` 用 `--base` 绑定树干，可选送审。仅 `feat/<plan> → main` 强制 `bbx_review`，默认一次全案审查。

`bbx_merge_branch` 免确认，验父子 `protect` 并集及绑定 `verified_sha` 和契约版本的子支 `gate` 绿灯。优先快进，分叉且文件无交集时用 `git merge-tree` 二父合并，重叠须同步。`parent_after` 记录父支落点。

树干 `bbx_merge_main` 释放锁等待人工确认，再加锁复核快进。

`bbx_branch` 冻结分支实例、基准、保护范围、计划或目标、门禁与预算。契约变化递增版本，重建轮换实例 ID。工兵继承计划和同实例同版本的最新阻断报告。

`bbx_submit` 按 `request_id` 幂等登记，预扣额度并持久化整批票据，启动独立作业宿主后立即返回票据。原参重放返回原票，同号异参报 `REQUEST_CONFLICT`。票据绑定实例、批次、切片、`lease_id`、`generation`、`attempt_id` 与 `binding`。

`ScopeLease` 的 `X` 按路径模式排他，统一 NFD 与大小写折叠，含未创建路径，无法证明模式不相交时拒绝并发。交卷核验重命名两端。`R-pin` 将可选 `read_pins` 冻结为 Git `(path, blob_oid)` 读集，吸纳时漂移报 `API_PIN_DRIFT`。

切片硬依赖 `jj >= 0.48`，预检失败报 `JJ_VERSION_UNSUPPORTED`。OCC 在主仓外按分支实例创建 Git 与 jj 共址的隔离仓，每次建区先同步冻结基线，再用 `jj workspace add` 按批次、切片和代次创建独立工作区。

独立作业宿主脱离 MCP stdio，断连不影响执行。工兵用 `TurnResult.deliverables` 列全相对 `base_sha` 的改动。`completed` 清单非空，`blocked` 空清单不产新候选。仅宿主按清单用临时索引与 `git commit-tree -p <base_sha>` 导出一次候选，持久化 `manifest_sha256` 与 `candidate_oid`。

`bbx_wait` 用 `wait_any` 有界等待（默认 240 秒），冻结分支尖端与读集，复核摘要、候选和范围，以 `git merge-tree` 构造合并候选。锁外在干净检出执行 `verify_cmd`，通过后重新加锁，复核实例、代次、租约、保护范围、读集与尖端，CAS 吸纳到 `child_wt` 并释放租约。工作树脏时报 `DIRTY_WORKTREE`。

`bbx_abort` 显式中止，按池实例、线程、轮次、租约与代次核实停止。宿主失联且停止未确认或共享池异常退出时，受影响作业进入 `UNKNOWN`，保留写占位，禁止重派和复用工作区。核验池端停止或外部绑定实证后方可解封。

`bbx_run`、`bbx_land_batch` 禁止无租约启动或发布，`bbx_update_spec` 改范围重查 `X` 互斥。`bbx_reverify` 复验已有候选。

`bbx_review` 核验 `child_wt` 洁净，锁定 `HEAD/base_ref`。命中 `protect` 并集或冲突标记即阻断，行尾空白仅提示。CoW 检出中 `gate` 失败报 `REVIEW_GATE_FAILED`，按日志路径归因，不重跑、不调用模型、不归档、不扣轮次。

`gate_only_skip` 可复用零交集同步或纯已审汇总证据，不覆盖阻断报告。`incremental` 审上轮问题与增量，`subbranch` 审子支三点差异。子支全通过且有树干直提或 `open_items` 时可用 `trunk_seam` 审接缝。`trunk_final` 审全案，覆盖未审子支。报告树外只读归档。仅基准漂移不扣修复轮次，每批至多修复复审 2 轮，每支累计至多 8 轮。

`bbx_exec` 用 `readonly` 探路与核验计划，用 `cow` 对已提交快照隔离排障，以 `repo_head_sha` 核对受验提交。工兵与审查器加载工作树根 `AGENTS.md`。`bbx_status` 严格只读，统计查询也不建锁、不改权限。它列出活跃分支契约，并按契约版本、受审 HEAD 与分支基准计算审查新鲜度。观测面板只读展示脱敏指标与账本。仓外工具无锁读取事实账本与 Git 元数据。

## 4. 全局架构红线

1. **四层单向依赖**：`boxes/` 各盒仅可导入标准库、`vocab/`、`contracts/` 与自身模块。`check_box_boundaries.py` 禁跨盒导入、编排包混入代码及引用废弃标志。
2. **安全守卫**。PAP 由 `guard-policy.json` 与 `contracts/guard_contract.py` 定义，本地仅追加 `deny_roots`。PIP 提供身份、锁与 OCC 绑定。PDP 按角色和沙箱冻结凭证。PEP 包括宿主钩子、线程级 Seatbelt 与 RPC 审批。
   - 启动和恢复均核验权限档案与 `approvalsReviewer="user"`。Seatbelt 和 RPC 共用凭证，禁联网、读凭据、扩权。RPC 禁 `jj` 与推送。
   - `exec:readonly` 全只读。可写回合限 `cwd` 与独立 `turn_tmp`（`TMPDIR`），确认停止才回收。`worker:worktree`（含 `branch_jj`）与 `review:cow` 的 `.git` 只读、`.jj` 禁访，RPC 禁写 Git。仅 `exec:cow` 可在副本内写 Git。
   - 宿主 `preflight` 在独立 CoW 副本跑门禁，不受审查线程沙箱约束。审查按冻结的 `scope.diff_range` 取证。
   - 工兵与受限子代理只读 brain/，主控只读切片（含 `--out` 限制）。`PreToolUse` 拒绝空或损坏输入，`untrusted` 禁写和执行。主控 `update-spec` 走 `ask`，`merge-main` 等按[确认清单](../boxes/conductor/rules/WORKFLOWS.md)走 `force_ask`。Shell 嵌套超三层时主控须确认，工兵禁用。
3. **三级并发锁与候选审计**。共享 Git 目录下仅按 `policy_lock → run_lock → slice_lock` 单向嵌套，物理锁仅保护元数据变更，执行模型或 `verify_cmd` 前全部释放。OCC 独立校验工作区绑定与候选 OID，审计提交身份、符号链接、写入范围和保护路径（含重命名两端），拒绝超过 `2 MiB` 的 blob。
4. **单指针只读快照与平滑交接**：所有运行态入口统一经 `~/.gemini-codex-runs/releases/current` 指向 `chmod -R a-w` 快照；发布切流须先排空旧池和旧版 OCC 写操作，释放启动锁后执行快照冒烟。MCP 桥拒绝契约版本不匹配的调用。
5. **绑定分支实例与保护并集**。分支锁绑定队长的仓库、分支和保护范围，守卫对派工、恢复及 `child_wt` 写入执行锁内保护与当前快照保护的并集。恢复须匹配分支实例，合流复核切片规约与当前快照保护。分支审查输出位于工作树外。
6. **分支交付**。守卫静态校验 `verify_cmd` 与 `gate`。开审、归档与合入均要求零开放租约（`ACTIVE`、`SUBMITTED`、`UNKNOWN`、`ORPHAN_PARKED`）。`lead` 按 `base_ref` 分流。子支验实例、版本、零租约、工作树洁净与 `verified_sha == HEAD`。树干交卷和合入 `main` 须新鲜 `PASS`、`intent_aligned == true` 且 `reviewed_sha == verified_sha == HEAD`。同步用 `git merge --no-edit <base>`，上游触及保护项时交回主控。

## 5. 顶层策略变动与归因对应表

| PAP 策略 | PIP 事实 | PDP 裁决 | PEP 执行与归因 | 防漂移检查 |
| :--- | :--- | :--- | :--- | :--- |
| `model-policy.json` 选模与预算 | 角色、模型目录 | `model_policy` | 查线程设置 | `check_model_policy.py` |
| `review-policy.json` 模式与判决 | 快照、门禁、历史报告 | `review_engine` | 查 OCC 审查回执 | `check_review_ssot.py` |
| `guard-policy.json` 路径与权限 | 身份、锁、工作区 | `security_guard` | 查 `policy_id`、钩子 `rule` 与 RPC `denial_rules` | `check_guard_ssot.py` |
| `repo-layout.json` 布局 | 路径 | 允许清单 | 静态报越界路径 | `check_repo_layout.py` |
| `doc-budgets.json` 预算 | 行数、词数 | 文件上限 | 静态报超限计数 | `check_docs_and_notes.py` |
