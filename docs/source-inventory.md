# BBX 迁移源码与契约对照

本表固定对照 Python 仓的 `34b70c13aa33e8052f001f2d97695b91aea87f88`。四层共有 133 个 Python 文件，包含 14 个包入口。另有两个无后缀 Git 钩子及 13 个 Conductor 文件。名称相同、已有登记或某个样本通过，都不能单独证明契约等价。

**读表方法**　第二列列出已登记或拟归属的 Go 包。只含包说明的 Python 文件由 Go 包目录承接。导出入口必须核对调用方和公开能力。列出多个包时，各自负责同一原版接口的不同部分。第三列是验收应当观察的行为。删减范围以[迁移边界](migration.md)为准。

**验收证据**　按源路径反查[单元登记](../tests/fixtures/migration/)，逐项核对包、样本、单测函数、集成文件和所属[场景套件](../tests/suites.json)。候选补丁与本地检出只用于定位负责人。提交、树、覆盖原始计数与独立运行记录按[验收规程](acceptance.md)归档。实测状态单独记录，便于合流后重验。

## 四层模块

按原版 `docs/architecture.md` 的模块清单及固定 Git 树核对。[依赖方向与状态权属](architecture.md)继续约束每个 Go 子包。跨盒验收只用公开端口。原版 `__init__.py` 若承载实际代码或公开导出，不能按包说明处理。


### 语汇

| 原版文件 | Go 归属 | 核对重点 |
|---|---|---|
| `vocab/__init__.py` | `vocab` | 公开 ID、错误与协议名，保留调用边界 |
| `vocab/errors.py` | `vocab` | 阶段、错误码、详情与退出状态 |
| `vocab/ids.py` | `vocab` | 引用、ID、普通和委派分支的合法性 |
| `vocab/protocol.py` | `vocab` | 固定协议、退出约定与状态目录布局 |

### 契约与策略

| 原版文件 | Go 归属 | 核对重点 |
|---|---|---|
| `contracts/__init__.py` | `contracts/` | 四层子包说明，无运行入口 |
| `contracts/cli/__init__.py` | `contracts/cli/` | 命令与投影包说明 |
| `contracts/cli/_cli_grammar.py` | `contracts/cli/grammar` | 命令、位置参数、互斥项和默认值 |
| `contracts/cli/_cli_mcp.py` | `contracts/cli/mcp` | 宿主工具到命令参数与超时的映射 |
| `contracts/cli/_cli_options.py` | `contracts/cli/grammar` | JSON 参数、路径与选项组合约束 |
| `contracts/cli/cli_contract.py` | `contracts/cli/grammar`、`contracts/cli/mcp` | 16.0 的 18 个 CLI 命令与 15 个 MCP 工具 |
| `contracts/cli/receipt_contract.py` | `contracts/cli/receipt` | 回执字段、历史过滤、失败与超长裁剪 |
| `contracts/policies/__init__.py` | `contracts/policies/` | 策略包说明 |
| `contracts/policies/guard_policy.py` | `contracts/policies/guardpolicy` | 守卫默认值、目录追加与配置拒绝 |
| `contracts/policies/model_policy.py` | `contracts/policies/modelpolicy` | 角色档位、推理强度和预算约束 |
| `contracts/policies/review_policy.py` | `contracts/policies/reviewpolicy` | 审查模式和验测命令规则 |
| `contracts/ports/__init__.py` | `contracts/ports/` | 端口包说明 |
| `contracts/ports/guard_contract.py` | `contracts/ports/guard` | SecurityGuardPort 和绑定查询 |
| `contracts/ports/lead_contract.py` | `contracts/ports/lead` | LeadPort、用量与绑定回调 |
| `contracts/ports/ledger_contract.py` | `contracts/ports/ledger` | FactLedgerPort、事件和统计 |
| `contracts/ports/review_contract.py` | `contracts/ports/review` | ReviewPort、请求与裁决 |
| `contracts/ports/runner_contract.py` | `contracts/ports/runner` | CodexRunnerPort、轮次和只读池状态 |
| `contracts/ports/worktree_contract.py` | `contracts/ports/worktree`、`contracts/ports/worktree/snapshot` | WorktreeOccPort、WorkerBudgetPort 与共享快照值 |
| `contracts/primitives/__init__.py` | `contracts/primitives/` | 原语包说明 |
| `contracts/primitives/atomic_io.py` | `contracts/primitives/atomicio` | 临时文件、原子替换、同步和锁释放 |
| `contracts/primitives/batch_edits.py` | `contracts/primitives/batchedits`、`contracts/primitives/pathrules/unicodecanon`、`contracts/primitives/pysource` | 行段、改名、语法及批次失败原子性 |
| `contracts/primitives/json_strict.py` | `contracts/primitives/jsonstrict` | 同名键、非法编码、非有限数与整数精度 |
| `contracts/primitives/path_rules.py` | `contracts/primitives/pathrules`、`contracts/primitives/pathrules/unicodecanon` | 规范等价、大小写、保护模式与写集交叠 |
| `contracts/primitives/runtime_env.py` | `contracts/primitives/runtimeenv` | 规范路径、环境键白名单和主工作树 |
| `contracts/primitives/schema.py` | `contracts/primitives/schema` | 必填键、未知键与类型错误 |
| `contracts/primitives/source_metrics.py` | `contracts/primitives/pathrules/unicodecanon`、`contracts/primitives/pysource`、`contracts/primitives/sourcemetrics` | 热点路径、基线与变更后复杂度 |
| `contracts/primitives/text_budget.py` | `contracts/primitives/textbudget` | UTF-8 边界与裁剪回执 |

### 运行盒入口与中继

| 原版文件 | Go 归属 | 核对重点 |
|---|---|---|
| `boxes/__init__.py` | `boxes/` | 运行盒命名空间说明 |
| `boxes/agy_relay/__init__.py` | `boxes/agy_relay` | 真实中继逻辑。会话绑定、恢复、收件方、用量和报告 |

### 运行器

| 原版文件 | Go 归属 | 核对重点 |
|---|---|---|
| `boxes/codex_runner/__init__.py` | `boxes/codex_runner`、`boxes/codex_runner/transport`、`boxes/codex_runner/turn`、`boxes/codex_runner/defaults` | CodexRunner、PoolTransport、工兵指令及排空与停止超时 |
| `boxes/codex_runner/_admission.py` | `boxes/codex_runner/daemon` | 连接准入、槽位占用与超配拒绝 |
| `boxes/codex_runner/_app_hold.py` | `boxes/codex_runner/apphold` | 进程持有期间的生命期与释放 |
| `boxes/codex_runner/_client_session.py` | `boxes/codex_runner/client` | 请求、会话归属与中断后的状态 |
| `boxes/codex_runner/_codec.py` | `boxes/codex_runner/protocol` | 严格解码和协议错误 |
| `boxes/codex_runner/_defaults.py` | `boxes/codex_runner/defaults` | 热池配置、超时和运行参数唯一来源 |
| `boxes/codex_runner/_detach.py` | `boxes/codex_runner/detach` | 脱离前台后的资源、诊断和终止 |
| `boxes/codex_runner/_diagnostics.py` | `boxes/codex_runner/diagnostics` | 诊断边界、脱敏和尺寸限制 |
| `boxes/codex_runner/_frames.py` | `boxes/codex_runner/protocol` | 帧上限、分段和不完整输入 |
| `boxes/codex_runner/_settings.py` | `boxes/codex_runner/settings` | 工具链设置、覆盖与持久化边界 |
| `boxes/codex_runner/_stops.py` | `boxes/codex_runner/stops` | 已停止、停止未知及离线确认 |
| `boxes/codex_runner/_supervisor.py` | `boxes/codex_runner/daemon` | 进程监督、失联和资源回收 |
| `boxes/codex_runner/_turn_usage.py` | `boxes/codex_runner/protocol` | 吞吐、缓存命中与实际用量 |
| `boxes/codex_runner/app_server.py` | `boxes/codex_runner/appserver`、`boxes/codex_runner/protocol` | 应用服务请求、响应与乱序通知 |
| `boxes/codex_runner/catalog.py` | `boxes/codex_runner/catalog` | 可用模型与工具目录读取 |
| `boxes/codex_runner/daemon.py` | `assembly/cmd/bbx-pool-daemon`、`boxes/codex_runner/daemon` | 守护入口、并发、排空与进程终止 |
| `boxes/codex_runner/home.py` | `boxes/codex_runner/home` | 工作目录、配置根及会话隔离 |
| `boxes/codex_runner/model_tiers.py` | `boxes/codex_runner/modeltiers` | 模型选择与档位策略交接 |
| `boxes/codex_runner/runner.py` | `boxes/codex_runner` | 执行、停止回执、探测与热池状态 |
| `boxes/codex_runner/transport.py` | `boxes/codex_runner/transport` | 连接复用、断开和响应归属 |
| `boxes/codex_runner/turn.py` | `boxes/codex_runner/turn` | 冻结权限、轮次信封与最终状态 |
| `boxes/codex_runner/wire.py` | `boxes/codex_runner/protocol` | 线上消息格式、协商与拒绝 |

### 事实账本与审查

| 原版文件 | Go 归属 | 核对重点 |
|---|---|---|
| `boxes/fact_ledger/__init__.py` | `boxes/fact_ledger` | FactLedger 的外部可用能力 |
| `boxes/fact_ledger/_index.py` | `boxes/fact_ledger` | 索引、既有行与尾部修复 |
| `boxes/fact_ledger/agy_meter.py` | `boxes/fact_ledger` | AGY 用量与归属 |
| `boxes/fact_ledger/ledger.py` | `boxes/fact_ledger` | 追加、幂等和事件查询 |
| `boxes/fact_ledger/projection.py` | `boxes/fact_ledger` | 对外字段和统计口径 |
| `boxes/fact_ledger/storage.py` | `boxes/fact_ledger` | 日 JSONL、并发写和未完成尾行 |
| `boxes/review_engine/__init__.py` | `boxes/review_engine` | 审查入口和端口绑定 |
| `boxes/review_engine/engine.py` | `boxes/review_engine` | 执行、失败和归档结果 |
| `boxes/review_engine/envelope.py` | `boxes/review_engine` | 冻结目标、指令、证据与输入边界 |
| `boxes/review_engine/modes.py` | `boxes/review_engine` | 模式选择和刷新条件 |
| `boxes/review_engine/preflight.py` | `boxes/review_engine` | 路径保护、预检及门禁拒绝 |
| `boxes/review_engine/report.py` | `boxes/review_engine` | 裁决字段、意图与受审提交一致 |

### 守卫

| 原版文件 | Go 归属 | 核对重点 |
|---|---|---|
| `boxes/security_guard/__init__.py` | `boxes/security_guard` | SecurityGuard、敏感目录集合及发布规则清单 |
| `boxes/security_guard/_auth.py` | `boxes/security_guard` | 会话身份、可信边界和委派来源 |
| `boxes/security_guard/_bbx_policy.py` | `boxes/security_guard` | BBX 路径和验测命令判定 |
| `boxes/security_guard/_file_policy.py` | `boxes/security_guard` | 文件访问、保护范围和路径别名 |
| `boxes/security_guard/_git_policy.py` | `boxes/security_guard` | Git 操作权限与授权边界 |
| `boxes/security_guard/_git_scan.py` | `boxes/security_guard` | Git 命令识别和参数归属 |
| `boxes/security_guard/_segment.py` | `boxes/security_guard` | 命令分段、引号与组合 |
| `boxes/security_guard/_shell_bindings.py` | `boxes/security_guard` | 变量、目录与命令绑定 |
| `boxes/security_guard/_turn_commands.py` | `boxes/security_guard` | 角色与可运行命令的对应关系 |
| `boxes/security_guard/bbx_command.py` | `boxes/security_guard` | BBX 请求分类与参数 |
| `boxes/security_guard/codex_guard.py` | `boxes/security_guard` | Codex 入口、身份和工具裁决 |
| `boxes/security_guard/command_policy.py` | `boxes/security_guard` | 命令策略及拒绝原因 |
| `boxes/security_guard/defaults.py` | `boxes/security_guard` | 固定路径、发布规则和配置唯一性 |
| `boxes/security_guard/git_fence.py` | `boxes/security_guard` | 仓库状态检查与拒绝回执 |
| `boxes/security_guard/host_guard.py` | `boxes/security_guard` | 宿主事件、分支锁和授权范围 |
| `boxes/security_guard/policy.py` | `boxes/security_guard` | 策略根、敏感路径和保护键 |
| `boxes/security_guard/relay.py` | `boxes/security_guard` | 中继角色、委派权限与接收方 |
| `boxes/security_guard/rpc_approval.py` | `boxes/security_guard` | RPC 请求、审批结果和拒绝规则 |
| `boxes/security_guard/sandbox.py` | `boxes/security_guard` | 回合沙箱、可写目录和权限冻结 |
| `boxes/security_guard/shell_guard.py` | `boxes/security_guard` | Shell 请求静态判定与失败语义 |

### 工作树与并发控制

| 原版文件 | Go 归属 | 核对重点 |
|---|---|---|
| `boxes/worktree_occ/__init__.py` | `boxes/worktree_occ` | WorktreeOccEngine 的公开入口 |
| `boxes/worktree_occ/_absorb.py` | `boxes/worktree_occ` | 合成后再验、所有权和唯一发布 |
| `boxes/worktree_occ/_budget.py` | `boxes/worktree_occ` | 预算预约、消耗、未启动与写入失败 |
| `boxes/worktree_occ/_camp.py` | `boxes/worktree_occ` | 驻留工兵交接及终止 |
| `boxes/worktree_occ/_candidate_tree.py` | `boxes/worktree_occ` | 交付清单、变更树、读写证据及提交身份 |
| `boxes/worktree_occ/_clones.py` | `boxes/worktree_occ` | 保留写时复制沙箱和停止证明，退役旧实体克隆 |
| `boxes/worktree_occ/_context_pack.py` | `boxes/worktree_occ`、`contracts/primitives/pathrules/unicodecanon`、`contracts/primitives/pysource` | 冻结基线、补读、行段定位和大小限制 |
| `boxes/worktree_occ/_delegations.py` | `boxes/worktree_occ` | 委派范围、代际、接管及终止 |
| `boxes/worktree_occ/_edits.py` | `boxes/worktree_occ` | 基线对象、编辑与整批应用 |
| `boxes/worktree_occ/_engine.py` | `boxes/worktree_occ` | 端口装配、状态入口与调用边界 |
| `boxes/worktree_occ/_gate_runtime.py` | `boxes/worktree_occ` | 验测进程、隔离与回执 |
| `boxes/worktree_occ/_gc.py` | `boxes/worktree_occ` | 干跑零造锁、四桶引用及永久证据保留 |
| `boxes/worktree_occ/_git.py` | `boxes/worktree_occ` | 有效索引、真实 Git、身份重绑与条件更新 |
| `boxes/worktree_occ/_group_bisect.py` | `boxes/worktree_occ` | 成组失败后的归因与隔离 |
| `boxes/worktree_occ/_journals.py` | `boxes/worktree_occ` | 未发布事务的恢复、幂等及拒绝误清 |
| `boxes/worktree_occ/_landing.py` | `boxes/worktree_occ` | 批次提交、部分交付与分支尖端 |
| `boxes/worktree_occ/_lease_state.py` | `boxes/worktree_occ` | 租约、停止不明和持久事实 |
| `boxes/worktree_occ/_leases.py` | `boxes/worktree_occ` | 互斥、占用、交接和释放 |
| `boxes/worktree_occ/_legacy_jj_gc.py` | 获批退役 | 仅退役旧 jj 清收，保留正常活性约束 |
| `boxes/worktree_occ/_locators.py` | 获批退役 | 仅退役版本回滚专用租约侧表 |
| `boxes/worktree_occ/_merge.py` | `boxes/worktree_occ` | 冻结验收、逐次确认、条件合入及永久回执 |
| `boxes/worktree_occ/_rebase.py` | `boxes/worktree_occ` | 基线变化、重放和中断恢复 |
| `boxes/worktree_occ/_recast.py` | `boxes/worktree_occ` | 重铸清单、旧候选归属与恢复 |
| `boxes/worktree_occ/_records.py` | `boxes/worktree_occ` | 分支及委派实例、租约投影与绑定检查 |
| `boxes/worktree_occ/_review.py` | `boxes/worktree_occ` | 评审轮次、过期判断和新鲜度 |
| `boxes/worktree_occ/_rounds.py` | `boxes/worktree_occ` | 启动、续作、账本与预算 |
| `boxes/worktree_occ/_snapshots.py` | `boxes/worktree_occ` | 分支快照、合入证据和工作树注册 |
| `boxes/worktree_occ/_spec.py` | `boxes/worktree_occ` | 规格归一、有效保护并集与重放 |
| `boxes/worktree_occ/_stage.py` | `boxes/worktree_occ` | 暂存资格和引用 |
| `boxes/worktree_occ/_state.py` | `boxes/worktree_occ` | 文件、锁序、归档和运行索引 |
| `boxes/worktree_occ/_status.py` | `boxes/worktree_occ` | 活跃与历史、代际和过滤 |
| `boxes/worktree_occ/_verify.py` | `boxes/worktree_occ` | 本地及合并后验测、失败和超时 |
| `boxes/worktree_occ/_worker.py` | `boxes/worktree_occ` | 工兵请求、回执与停止状态 |
| `boxes/worktree_occ/hooks/rules.py` | `assembly/cmd/bbx-git-hook`、`boxes/worktree_occ/hooks` | 路径、对象、链接和提交卡片规则 |

### 总装

| 原版文件 | Go 归属 | 核对重点 |
|---|---|---|
| `assembly/__init__.py` | `assembly/` | 总装命名空间说明 |
| `assembly/_defaults.py` | `assembly/defaults` | 入口默认值、协议预算与超时 |
| `assembly/bbx_cli.py` | `assembly/cli`、`assembly/cmd/bbx` | CLI 参数、路由、状态、错误和退出码，另验真实 bbx 入口 |
| `assembly/bbx_job_host.py` | `assembly/cmd/bbx-job-host`、`assembly/jobhost` | 作业宿主进程、交接、退出和孤儿处理 |
| `assembly/bbx_mcp.py` | `assembly/cmd/bbx-mcp`、`assembly/mcp` | stdio、取消、重连及工具版本 |
| `assembly/build_release.py` | `assembly/cmd/bbx-release`、`assembly/release`、`assembly/cmd/bbx-mcp` | 双快照、只读权限、排空、原子切流 |
| `assembly/codex_hook.py` | `assembly/codexhook`、`assembly/cmd/bbx-codex-hook` | Codex 项目宿主事件、准入、交互和失败响应 |
| `assembly/codex_project.py` | `assembly/cmd/bbx-codex-mode`、`assembly/codexproject` | 指定仓启用、状态和停用，不替用户建立信任 |
| `assembly/confirmation.py` | `assembly/confirmation` | 按[获批例外](migration.md)由 Go 调用系统的 `/usr/bin/osascript`。固定 AppleScript 仅展示作为单独参数传入的提示并返回用户选择，Go 处理超时和裁决 |
| `assembly/container.py` | `assembly/container`、`assembly/lead`、`assembly/ledger` | 唯一端口装配、写锁、事件、GC 和失败归属 |
| `assembly/egress.py` | `assembly/egress` | 输出唯一性、回执编码、超限与 stderr |
| `assembly/runtime_hook.py` | `assembly/runtimehook`、`assembly/cmd/bbx-runtime-hook` | 运行时宿主事件、鉴权与协议输出 |

## 宿主、Git 与发布入口

每个可执行入口都要以真实进程验证输入、输出、退出码及对磁盘的影响。包级或模拟端口的通过结果不能替代安装后调用。

| 原版入口 | 目标与验收要求 |
|---|---|
| AGY 的 `assembly/runtime_hook.py` | `assembly/runtimehook` 接收宿主事件。核对 `PreToolUse`、子会话标识、缺失字段时的拒绝、确认与事件回执。 |
| Codex 的 `assembly/codex_hook.py` | `assembly/codexhook` 接收挂载项目的事件。核对 `SessionStart` 只向根会话注入规则、`PreToolUse` 的工具判定，以及和当前快照的绑定。 |
| `boxes/worktree_occ/hooks/pre-commit` | `assembly/cmd/bbx-git-hook` 以文件名选择入口。按有效索引检查范围、对象大小、链接和保护目录。 |
| `boxes/worktree_occ/hooks/commit-msg` | 同一二进制按 Git 所给消息路径验证标题和正文，绑定本轮三个尾签。用不匹配的尾签验证拒绝。 |
| `assembly/bbx_cli.py`、`assembly/bbx_mcp.py` | 核对独立 CLI 和 stdio 服务的可执行入口、18 个子命令与 15 个工具。MCP 不暴露 `lead`、`recast`、`gc`。CLI 默认带历史，MCP 默认只列活跃分支。 |
| `assembly/bbx_job_host.py`、`boxes/codex_runner/daemon.py` | 分别验证作业宿主和热池守护进程的启动、握手、资源继承、停止与异常退出。 |
| `assembly/build_release.py`、`scripts/publish-release.sh` | 验证 `bbx-runtime` 与 `bbx-conductor` 在相同提交下构建，校验只读清单、排空、写锁与 `current` 原子切换。对切换失败要确认旧指针仍有效。 |

原版在目标运行时内加载 MCP 宿主超时。Go 发布器通过所选快照的 `bbx-mcp --release-host-timeout` 取得同一项数据。这个内部发布入口只接受单个固定参数，读取目标自身的策略并输出一个正整数。构建和复用都核对目标预算，探针失败时停止切流。宿主钩子时限仍取发布器自身的配置。运行时 CLI 仍是 18 个子命令，MCP 握手和 15 个工具不变。

工兵仓两个 Git 钩子的原始对象分别为 `6eb871a0d772812a2da4cd8de4f0cab993d4b0ec` 与 `4e1f8072d1dfdecc6a57b255b6a91a8423632e0b`。按 `hooks/rules.py` 反查冻结样本中的 `hook_sources`，另核对两个安装路径、文件模式和二进制来源。本仓自身的 `bbx-check` 提交钩子单独验收。

## 脚本与工程检查

固定版本的 `scripts/` 有 29 个文件。其中 16 个检查入口在[场景清单](../tests/suites.json)按 `checks[].id` 登记。下表给出原文件与核对位置，混合使用静态规则、契约验证和人工评审的项目须分别保留证据。

| 原版文件 | Go 归属或复核方式 |
|---|---|
| `scripts/checks/check_fast.py` | `cmd/bbx-check` 汇总位置、原因和退出状态 |
| `scripts/checks/check_repo_layout.py` | `internal/check/source` 与发布清单核对实际文件 |
| `scripts/checks/check_box_boundaries.py` | `internal/check/architecture` 核对层次、盒边界与测试依赖 |
| `scripts/checks/check_primitives_ssot.py` | `internal/check/architecture` 配合跨层调用方证据 |
| `scripts/checks/check_architecture_docs.py` | `internal/check/catalog`、架构文档与域归属清单 |
| `scripts/checks/check_docs_and_notes.py` | `merge` 及首父评审，核实基线、适用范围与批准的差异 |
| `scripts/checks/check_test_suites.py` | `internal/check/catalog` 核对场景归属与运行层级 |
| `scripts/checks/check_no_test_backdoors.py` | 架构检查、单测结果与断言有效性评审 |
| `scripts/checks/check_hardcoding_ssot.py` | 检查策略与默认值位置，外加源码引用评审 |
| `scripts/checks/check_lifecycle_coverage.py` | 资源所有者登记，隔离目录、锁、进程与释放异常的集成验证 |
| `scripts/checks/check_handoff_contracts.py` | `contracts/ports` 及总装核对端口类型、最小参数和错误语义 |
| `scripts/checks/check_mcp_schemas.py` | `contracts/cli/mcp` 与宿主核对所有工具 Schema |
| `scripts/checks/check_output_ssot.py` | `contracts/cli/receipt`、`assembly/egress` 及真实回执 |
| `scripts/checks/check_guard_ssot.py` | `guardpolicy`、守卫与编排规则的确认清单一致性 |
| `scripts/checks/check_model_policy.py` | `modelpolicy`、运行器与计划示例的档位和限制 |
| `scripts/checks/check_review_ssot.py` | `reviewpolicy`、审查盒与 Conductor 模板的模式和信封 |
| `scripts/__init__.py`、`scripts/checks/__init__.py` | 脚本包说明由 Go 工具目录承接 |
| `scripts/checks/_common.py` | 由检查器各自负责的命令、路径和诊断入口承接 |
| `scripts/checks/docs_history.py` | `internal/check/merge` 复核提交链，另验文档修改依据 |
| `scripts/checks/markdown_sources.py` | 文档链接、来源与章节检查需有反例 |
| `scripts/checks/plugin_sources.py` | 核对发布物中的插件规则、提示词与策略来源 |
| `scripts/checks/test_suites.py` | `internal/check/catalog` 与分层测试入口核对认领 |
| `scripts/codex-mode.py` | `assembly/cmd/bbx-codex-mode` 和 `assembly/codexproject` 处理项目启用、状态与停用 |
| `scripts/gen_architecture_index.py` | 原版索引对应本表、架构归属及迁移登记，须另验生成内容和漂移检测 |
| `scripts/gen_cli_reference.py` | 按 `contracts/cli/grammar` 的命令说明及选项核对参考文档 |
| `scripts/publish-release.sh` | 由 Go 发布入口承接，切换成功与写入失败均需实证 |
| `scripts/run_node_tests.mjs` | 原版 Observer 独立运行，保留只读对照，不随 Go 运行时发布 |
| `scripts/run_tests_parallel.py` | `bbx-check` 的各级测试、慢例和失败复现，分别核对缓存与实跑 |

## 非 Python 资源

- **编排规则**　按相对路径、模式及 Git 对象核对 `boxes/conductor/`。四份角色为 `agents/bbx-deputy-lead.md`、`agents/bbx-relay.md`、`agents/bbx-scout.md` 和 `agents/bbx-squad-lead.md`。插件清单为 `plugin.json`。
- **提示词与规则文件**　逐项核对 `prompts/CODEX.md`、`prompts/CODE_REVIEW_PROMPT.md`、`prompts/CODE_REVIEW_SCHEMA.json`、`prompts/PLAN_AUDIT_PROMPT.md`、`rules/GEMINI.md`、`rules/REPO_HYGIENE.md`、`rules/WORKFLOWS.md`、`skills/bbx-plan-max/SKILL.md`。原版 Conductor 树为 `d2bf3ccead71e6aaaea875489434a89809a5ab95`。允许从 `REPO_HYGIENE.md` 删除仅涉及 `docs/rollback.md` 的行。其他差异须逐条复核。
- **产品策略**　`guard-policy.json`、`model-policy.json`、`review-policy.json` 分别对应 `contracts/policies/` 的 `guardpolicy`、`modelpolicy`、`reviewpolicy`。核对原始配置、Go 默认值、允许的覆盖范围和发布物一致性。
- **工程配置**　`repo-layout.json` 对应路径准入和发布物边界，`doc-budgets.json` 对应文档篇幅治理。原 `Makefile` 的 `observe`、`gen`、`check-fast`、`check` 分别对应外部观测、生成核对、快速检查及合流验收。须分别证明覆盖的行为。文档和编排中的原工程命令不能作为本仓命令存在的证据。
- **项目资料**　`AGENTS.md`、`README.md`、`docs/`、`.agents/notes/`、`.agents/rules/philosophy.md`、`.codex/config.toml` 与 `.gitignore` 分别核对工作约定、外部指引、架构和生命周期、决策史、工程原则、本地设置及忽略范围。历史说明留在原版 Git 树查阅。专用于版本回滚的规程不成为首个 Go 稳定版的运行要求。
- **测试资产**　`tests/suites.json` 保存场景归属。`tests/_support/subagent_lock.cases.json` 的保护路径与完整锁解析要分开对照，保留原始记录、角色、分支和字段错误。
- **原版 Observer**　`bbx-observer/` 的读取器、服务、静态资源、命令及测试均留在独立项目。由原入口读取本轮 Go 版实际产生的任务和合入记录、日 JSONL、池状态、时间线与告警。比对读取前后的业务数据，验证只读约束。

## 套件与复验

原版的行为模板以 `tests/suites.json` 的 `patterns` 和各套件说明为准。辅助夹具只给出输入、前置状态与观察方法。断言要核对行为、负例和副作用。相同数量的测试文件或一个通过的映射单元都不足以签收整套。

| 原版套件 | 必须保留的可观察行为 |
|---|---|
| `security-guard` | 凭据、宿主身份、锁和审批 |
| `conductor-and-observer` | 编排约束、AGY 计量与中继控制 |
| `codex-runner` | 协议、目录、档位、流复用、停止与回收 |
| `lease-kernel` | 授权、互斥、停止未知和中断恢复 |
| `occ-core` | 工作树、上下文、候选、重铸及验测 |
| `occ-gc` | 引用分桶、干跑、活跃委派与冷归档 |
| `occ-plan-tree` | 委派、分支合流和清理 |
| `review-engine` | 预检、模式、刷新和归档 |
| `cli-and-protocol` | 命令、契约、桥接、回执和账本 |
| `repo-fences` | 源码准入、架构与套件管理 |
| `dirty-rollback` | 保留脏工作树保护、正常恢复与失败原子性，退役双向版本回滚 |
| `assembly-release-smoke` | 快照构建、只读发布和同一候选的端到端冒烟 |
| `assembly-mcp-and-hooks` | 服务、安装、确认、会话与原版观测 |
| `assembly-occ-delivery` | 从建支至合入、中止、故障恢复和清理 |
| `observer-node` | 原项目只读读取和显示本轮事实 |

1. 用 `git ls-tree -r --name-only` 分别列出原版固定提交和待验 Go 提交。按原始相对路径逐行核对本表。对 Conductor 另用 `git ls-tree -r` 比较模式和对象 ID。
2. 用 `git show <Go提交>:tests/fixtures/migration/<单元>.json` 核对 `source`、`package`、`fixture`、`contract`、`integration` 与 `suite`。一个文件对应多个包时分别核验所有交接点。无直接登记的包说明记录结构依据，公开门面核对实际导出和调用场景。
3. 按[验收命令](acceptance.md)核对同一候选及所有引入的提交。常规测试使用固定端口响应，程序判定输入、状态、证据和验收资格。逐包只统计本轮单测覆盖，集成、系统与竞态结果分列。
4. 真实模型生成候选、执行语义审查，按任务和提交关联程序证据，模型等待、用量与费用单列。独立核对人工确认、合入回执和原版 Observer。任一保留项未验证均应标为待验。
