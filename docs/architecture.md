# ARCHITECTURE — BBX 四层黑盒协同总览

## 1. 分层拓扑

实线表示依赖，虚线表示发布。只有 `assembly/` 认识所有具体黑盒，负责装配回调并导出运行时与编排规则的两件套只读快照。

```mermaid
flowchart LR
  A["assembly/ 唯一总装"] --> B["boxes/ 互不可见"]
  B --> C["contracts/ 公开契约"]
  C --> V["vocab/ 纯值语汇"]
  A -.-> S["releases/current"]
  S -.-> R["bbx-runtime 无头运行时"]
  S -.-> D["bbx-conductor 编排规则"]
  R -->|记录| F["磁盘事实"]
  O["顶层 bbx-observer/"] -->|只读| F
```

- `contracts/` 顶层仅留 `__init__.py` 与四子包，依赖方向为 `cli → ports → policies → primitives`。命令契约定义语法与投影，Port 定义能力与交接值，策略层只定义 Schema 和加载规则。契约层禁可变全局状态。
- `contracts/primitives/` 只收至少两个跨盒或跨层调用方共用的确定性逻辑，仅依赖标准库、`vocab/` 与自身。AST 门禁锁定唯一归属，严格 JSON 归 `json_strict`，原子写归 `atomic_io`，宿主环境与 Git 环境清理归 `runtime_env`，批量编辑与上下文行段归 `batch_edits`。
- `vocab/` 仅依赖标准库，禁 I/O 与单盒枚举。`ids.py` 定义纯值 ID、Git 引用与委派分隔符 `--dep-`，`errors.py` 定义 `BbxError`，`protocol.py` 管固定协议、退出码和 `.git/bbx/` 布局。

## 2. 按域路由

| 域文档 | 认领范围 | 核心接缝 | 阅读时机 |
| --- | --- | --- | --- |
| [执行与并发控制](architecture/execution-occ.md) | OCC、队长通信、工兵运行器与作业宿主 | 冻结基线 → 按需上下文与批量编辑 → 纯 Git 候选验测与吸纳 | 调整委派、热池、写范围、合流或异常恢复 |
| [安全守卫](architecture/security-guard.md) | 守卫、编排规则、宿主钩子与确认 | 身份与分支锁 → 权限凭证 → Seatbelt 与 RPC | 改动授权、路径保护、命令审批或人工确认 |
| [审查与交付](architecture/review-delivery.md) | 审查引擎、审查策略与契约 | 冻结快照 → 前置门禁 → 审查信封与归档回执 | 判断审查范围、失败归因、证据新鲜度或合入资格 |
| [运行时接口与发布](architecture/runtime-surface.md) | CLI、MCP、账本、面板与快照构建 | 命令与回执投影、本机只读观测、原子切流 | 改动外部接口、事件、面板或发布流程 |

## 3. 代码真源清单（自动生成）

<!-- BEGIN GENERATED: bbx-architecture-index -->
| 四层模块 | 文件、公开 Port 或盒类型 |
| --- | --- |
| `vocab/` | `errors.py`、`ids.py`、`protocol.py` |
| `contracts/primitives/` | `atomic_io.py`、`batch_edits.py`、`json_strict.py`、`path_rules.py`、`runtime_env.py`、`schema.py`、`source_metrics.py`、`text_budget.py` |
| `contracts/policies/` | `guard_policy.py`、`model_policy.py`、`review_policy.py` |
| `contracts/ports/` | `guard_contract.py` → `SecurityGuardPort`、`lead_contract.py` → `LeadPort`、`ledger_contract.py` → `FactLedgerPort`、`review_contract.py` → `ReviewPort`、`runner_contract.py` → `CodexRunnerPort`、`worktree_contract.py` → `WorkerBudgetPort`, `WorktreeOccPort` |
| `contracts/cli/` | `_cli_grammar.py`、`_cli_mcp.py`、`_cli_options.py`、`cli_contract.py`、`receipt_contract.py` |
| `boxes/agy_relay/` | Python 运行盒 |
| `boxes/codex_runner/` | Python 运行盒 |
| `boxes/conductor/` | 非 Python 插件包 |
| `boxes/fact_ledger/` | Python 运行盒 |
| `boxes/review_engine/` | Python 运行盒 |
| `boxes/security_guard/` | Python 运行盒 |
| `boxes/worktree_occ/` | Python 运行盒 |
| `assembly/` | `_defaults.py`、`bbx_cli.py`、`bbx_job_host.py`、`bbx_mcp.py`、`build_release.py`、`codex_hook.py`、`codex_project.py`、`confirmation.py`、`container.py`、`egress.py`、`runtime_hook.py` |

| 策略真源与静态门禁 | 类型或说明 |
| --- | --- |
| `doc-budgets.json` | 配置 |
| `guard-policy.json` | 策略 |
| `model-policy.json` | 策略 |
| `repo-layout.json` | 配置 |
| `review-policy.json` | 策略 |
| `scripts/checks/check_architecture_docs.py` | Check architecture and README sections, domain routing and exclusive module ownership. |
| `scripts/checks/check_box_boundaries.py` | Enforce four-layer boundaries, script isolation, single-box contract tests and cleanroom rules. |
| `scripts/checks/check_docs_and_notes.py` | Check repository documentation offline, or enforce history against a pinned base. |
| `scripts/checks/check_fast.py` | Run static gates and read-only generator checks in one interpreter. |
| `scripts/checks/check_guard_ssot.py` | Check guard policy, production sandbox settings and conductor confirmation lists. |
| `scripts/checks/check_handoff_contracts.py` | Audit Port bindings, private storage and typed receipts without importing runtime modules. |
| `scripts/checks/check_hardcoding_ssot.py` | Reject private protocol values, policy defaults and unsafe observer diagnostics. |
| `scripts/checks/check_lifecycle_coverage.py` | Check cache roots and repository state directories against the lifecycle register. |
| `scripts/checks/check_mcp_schemas.py` | Verify MCP tool schemas stay compatible with Antigravity's linear-time regex validator. |
| `scripts/checks/check_model_policy.py` | Check the plan audit examples against the runtime model policy. |
| `scripts/checks/check_no_test_backdoors.py` | Keep test controls out of production plugin code. |
| `scripts/checks/check_output_ssot.py` | Enforce output ownership, explicit receipt encoding and command projection boundaries. |
| `scripts/checks/check_primitives_ssot.py` | Enforce primitive ownership and restrict stateful operations to designated modules. |
| `scripts/checks/check_repo_layout.py` | Check the layout and local artifacts of a working tree or exported snapshot. |
| `scripts/checks/check_review_ssot.py` | Keep review routing, templates and envelope construction in review_engine. |
| `scripts/checks/check_test_suites.py` | Check test suite ownership, file sizes and OCC/Lease class sizes. |
<!-- END GENERATED: bbx-architecture-index -->

## 4. 全局架构红线

1. **四层单向依赖**。盒内导入无环，各盒只依赖标准库、`vocab/`、`contracts/` 与自身。总装和实现遵守同一公开 Port，跨盒只传冻结数据类、不透明 ID 与回调，禁止私读邻盒存储或跨盒持锁。模型按 Codex 官方协议与任务信封交接。
2. **权限不可绕过**。PAP 定义策略，PIP 提供身份、锁与工作区事实，PDP 据此裁决，PEP 在宿主钩子、线程沙箱与 RPC 执行。守卫静态校验 `verify_cmd` 与 `gate`。分支锁绑定仓库、分支和保护范围，派工、恢复与写 `child_wt` 均取锁与快照的保护并集。
3. **锁与写所有权分离**。OCC 锁序为 `policy_lock → run_lock → slice_lock`。模型调用与 `verify_cmd` 在锁外执行。租约持续占位，`protect` 只拒写。工兵在 `worker:readonly` 沙箱中依据冻结的 `base_sha` 请求补读或返回编辑。宿主在内存应用编辑，以 Git 对象合成候选。吸纳前 OCC 独立审计候选，重核范围、静态与动态读集和目标尖端。
4. **交付须有实证**。开审、归档与合入前须零开放租约（`ACTIVE`、`SUBMITTED`、`UNKNOWN`）。子支凭冻结门禁交卷，只有树干可送审。合入 `main` 须 `FRESH`、`PASS`、`intent_aligned == true` 且 `reviewed_sha == verified_sha == HEAD`，每次均须人工确认。
5. **单指针切流**。发布与回滚均先核验只读快照，排空旧池与旧版 OCC 写操作，再原子替换 `releases/current`。禁止混用不同快照的插件或契约。
6. **观测永久只读**。顶层 `bbx-observer/` 独立读取磁盘事实和热池状态，禁写接口和双向同步。`bin/bbx` 不提供跨仓发现或会话轨迹读取能力。仓外治理只读追加事实与 Git 元数据，不回写仓库或阻塞交付。
