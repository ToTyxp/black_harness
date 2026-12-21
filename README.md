# BBX V10（无头沙箱工兵底座 × 多黑盒协同拓扑）

BBX V10 按 `assembly/ → boxes/ → contracts/ → vocab/` 单向依赖，经 `~/.gemini-codex-runs/releases/current` 导出三个插件。

## 核心能力与三件套正交导出

- **`bbx-runtime`（无头沙箱工兵底座）**。[CLI 契约](contracts/cli/cli_contract.py) 定义唯一对外命令口。CLI 13.0 提供 17 个子命令，无状态 Stdio 桥 `bbx-mcp` 据此派生 14 个工具。主控用 `bbx branch` 冻结分支契约，队长异步派工，独立作业宿主托管切片。`bbx review` 隔离审查并归档报告。运行时提供 `bbx exec --sandbox readonly|cow`、`bbx status --probe`、回环代理闭锁、`codex app-server` 热池、分槽 Fail-Closed 宿主钩子与追加事实账本。
- **`bbx-conductor`（0 行 Python 纯编排规则包）**：独立导出主控宪章、派工手册、分支队长 `bbx-squad-lead` 与副队长 `bbx-deputy-lead`、`/bbx-plan-max` 只读核验技能及审查指令模板；首锚点采用宿主原生计划 `Proceed`，尾锚点由底座钩子对 `merge-main` 返回 `force_ask` 强制人工逐次确认，可在宿主插件面板直接开关。
- **`bbx-observer`（只读观测侧车）**。通过 `bbx status <repo> --observer` 无锁、零写地查看脱敏批次、租约、合流与账本事件，另用 `bbx status --pool` 查看热池。面板不直读私有存储，不启动常驻任务。`--observer` 仅供 CLI 使用，不能与切片参数、`--pool`、`--probe` 或 `--stats` 混用。

## MCP 工具

- 核心工具（10 个）包括 `bbx_branch`、`bbx_delegate`、`bbx_submit`、`bbx_wait`、`bbx_abort`、`bbx_review`、`bbx_exec`、`bbx_merge_main`、`bbx_merge_branch` 和 `bbx_status`。
- 恢复工具（4 个）包括 `bbx_run`、`bbx_land_batch`、`bbx_update_spec` 和 `bbx_reverify`。另有 `lead`、`recast` 和 `gc` 仅支持 CLI。

## 异步派工与交卷

主队长可用 `bbx_delegate` 将独立子块委派给一层副队长，终验前接手已退租的未动范围。主队长用 `bbx_merge_branch` 合回直属委派支，树干全案审查覆盖全部委派成果。

1. 用 `bbx_submit`（`bbx submit`）提交单片或批量请求。必填 `request_id`，用 `allow` 或各切片的 `scope.allowed` 声明排他写范围（`X`），可用 `read_pins` 指定依赖文件的仓库相对路径（`R-pin`）。运行时登记 `ScopeLease` 并启动独立作业宿主，立即返回每片的票据。原参重试取回原票，同号异参报 `REQUEST_CONFLICT`。
2. 用 `bbx_status` 只读查看进度。用 `bbx_wait`（`bbx wait`）等待分支上任一未处置租约，也可用 `lease_ids` 限定范围。默认等待 240 秒，超时可再次等待，作业继续运行。MCP 断连后可在新连接中凭租约 ID 继续等待。
3. 需要中止时用 `bbx_abort`（`bbx abort`）指定单个 `lease_id`。运行时核实池端停止后释放租约。结果不明时 `UNKNOWN` 保留写范围，须核验绑定证据才能解封，禁止重派。

并行切片的写入模式须能证明互不相交，包括尚未创建的文件。运行时按 `policy_lock → run_lock → slice_lock` 顺序加锁，调用模型和执行 `verify_cmd` 前释放全部物理锁，租约继续保护写范围。

切片派工硬依赖 `jj >= 0.48`。派工前用 `jj --version` 检查版本。缺少 jj 或版本过低时，运行时报 `JJ_VERSION_UNSUPPORTED`，不回退到纯 Git 克隆。运行时在主仓外为每个分支实例建立共享的 jj 隔离仓，不在主仓创建 `.jj` 目录。

工兵只编辑文件并跑聚焦检查，不暂存、不提交、不运行 jj。结构化回执必填 `deliverables` 数组，列全相对冻结基线 `base_sha` 的交付改动，包括前几轮保留的改动。每项包含相对路径 `path`、操作 `op` 和 `from_path`。`rename` 用 `from_path` 指明原路径，`path` 指明新路径。其余操作（`add`、`modify`、`delete`）的 `from_path` 填 `null`。

`completed` 要求清单非空，`blocked` 提交空清单时不产生新候选。独立作业宿主仅按清单一次性导出以 `base_sha` 为唯一父提交的 Git 候选提交，未声明的改动留在草稿中。宿主持久化清单摘要与候选 OID。`bbx_wait` 复核候选和读集，用 `git merge-tree` 构造合并候选，在干净检出中执行 `verify_cmd`。验测通过且分支尖端、租约和读集等复核无误后才以 CAS 吸纳到 `child_wt`。

`bbx_run`、`bbx_land_batch` 与 `bbx_update_spec` 共用租约约束，变更写入范围须重查互斥。开审、归档和合入均要求无未处置租约。

Plan 子支和委派支通过冻结的 `make check-fast` 与聚焦单测后交卷。中途用无状态 `bbx_exec` 探查风险，结果不授予合入资格。仅以 `refs/heads/main` 为基准的树干调用 `bbx_review`，在隔离检出中跑全量 `make check`。

运行时按证据选择三种模式。`trunk_final` 对照父计划审查整树交付与跨支接缝，`incremental` 沿连续审查链复核问题与修复差异。整树审查通过且意图对齐后，仅可证的零交集同步 `main` 允许 `gate_only_skip` 省去模型审查。合入 `main` 须审查状态为 `FRESH`、裁决为 `PASS`、意图对齐且 `reviewed_sha == verified_sha == HEAD`。

## 在 Codex 项目中启用 BBX

AGY 保留原来的用法。macOS 本地 Codex 项目可选择让 Codex 负责计划、登记分支、派遣 AGY 队长、验收与交付。每个分支由一个 AGY 通信会话联系原生队长，队长向 Codex 工兵派工，树干统一送审。先确保 AGY 已登录并启用同一快照的两个插件，Codex 工兵环境可用。

```bash
~/.gemini/config/plugins/bbx-runtime/bin/bbx-codex-mode enable /path/to/repo
~/.gemini/config/plugins/bbx-runtime/bin/bbx-codex-mode status /path/to/repo
~/.gemini/config/plugins/bbx-runtime/bin/bbx-codex-mode disable /path/to/repo
```

启用命令只合并指定主工作树的本地钩子配置（由启用命令在项目的 .codex 目录生成 hooks.json）。在该项目用 Codex 的 `/hooks` 检查并信任 SessionStart 和 PreToolUse，再打开新会话。`status` 只报告本地注册和快照文件，信任状态由宿主掌握。停用或回退至不含主控钩子的快照前先运行 `disable`。源码入口为 `python3 -B scripts/codex-mode.py`，参数相同。

详见 [Codex 主控规程](boxes/conductor/prompts/CODEX.md) 和 [派工手册](boxes/conductor/rules/WORKFLOWS.md)。`bbx branch --coordinator codex` 绑定实例，`bbx lead` 启动或续接队长。子支验收核对 Git 实证，树干还须有本次通过的审查回执，树干合入 main 需要在本机弹窗确认。

## 目录与文件归属规范

- [AGENTS.md](AGENTS.md)：工程军规与门禁
- [docs/philosophy.md](docs/philosophy.md) · [docs/architecture.md](docs/architecture.md)：设计哲学、数据流、黑盒职责与安全红线
- [.agents/notes/](.agents/notes/) · [docs/postmortem/](docs/postmortem/)：演进决策账本与逃逸事故复盘
- 根目录 `guard-policy.json`、`model-policy.json`、`review-policy.json` 分别是安全、模型、审查策略的唯一真源。`repo-layout.json` 管布局，`doc-budgets.json` 管文档预算。
- `vocab/` 仅依赖标准库。`ids.py` 管纯值 ID 与引用解析，`protocol.py` 管退出码、`jj` 最低版本与 `.git/bbx/` 目录常量，`errors.py` 定义 `BbxError`。
- `contracts/` 顶层仅留 `__init__.py` 与四子包，跨包仅向下导入（`cli → ports → policies → primitives`）。
  - `contracts/primitives/` 提供确定性原语 `json_strict`、`atomic_io`、`path_rules`、`runtime_env`、`schema` 与 `source_metrics`。
  - `contracts/policies/` 定义三策略 Schema 与加载规则。
  - `contracts/ports/` 管能力与不可变交接，[observer_contract.py](contracts/ports/observer_contract.py) 定义跨语言投影。
  - `contracts/cli/` 的 `cli_contract.py` 管命令与 MCP 投影，[receipt_contract.py](contracts/cli/receipt_contract.py) 管生产端限幅与无损票据投影。
- `boxes/` 盒内依赖无环，盒间禁止互引，由 `assembly/` 统一装配。
- `assembly/` · `scripts/`：主流程总装根 [bbx_cli.py](assembly/bbx_cli.py)、MCP 桥 [bbx_mcp.py](assembly/bbx_mcp.py)、分槽钩子 [runtime_hook.py](assembly/runtime_hook.py)、快照构建器 [build_release.py](assembly/build_release.py)、原子切流脚本 [publish-release.sh](scripts/publish-release.sh) 与静态围栏 `scripts/checks/`
- `tests/`：单盒契约 `tests/contracts/` 与只读快照总装冒烟 `tests/assembly/`

## `bbx` 子命令参数速查（自动生成）

<!-- BEGIN GENERATED: bbx-cli-subcommands -->
| Subcommand | Operands | Options |
| --- | --- | --- |
| `branch` | `<repo>` | `--branch <value>` (required), `--coordinator <agy\|codex>`, `--base <value>`, `--plan <path>`, `--goal <value>`, `--gate <value>` (required), `--protect <value>`, `--agy-session <value>`, `--frozen-model <value>`, `--max-effort <low\|medium\|high>`, `--max-attempts <value>`, `--max-parallel <value>`, `--deadline-ts <value>`, `--reset` |
| `delegate` | `<repo>` | `--action <open\|shrink\|escalate\|takeover\|abort>` (required), `--branch <value>` (required), `--deputy-id <value>`, `--allow <value>`, `--read-pins <value>`, `--protect <value>`, `--goal <value>`, `--gate <value>`, `--max-attempts <value>`, `--max-parallel <value>`, `--deadline-ts <value>`, `--max-effort <low\|medium\|high>`, `--draft-sha <value>`, `--reason <value>` |
| `lead` | `<repo>` | `--branch <value>` (required), `--tier <flash\|inherit>` (required), `--conversation <value>`, `--action <sync\|repair>` |
| `submit` | `<repo>` | `--branch <value>` (required), `--request-id <value>` (required), `--intent <value>`, `--verify-cmd <value>`, `--allow <value>`, `--read-pins <value>`, `--protect <value>`, `--context-refs <value>`, `--plan <path>`, `--prior-review <path>`, `--agy-session <value>`, `--model <value>`, `--effort <low\|medium\|high>`, `--max-attempts <value>`, `--run-id <value>`, `--slices <value>` or `--slices-file <path>` |
| `wait` | `<repo>` | `--branch <value>` (required), `--lease-ids <value>`, `--timeout-sec <value>` |
| `abort` | `<repo>` | `--branch <value>` (required), `--lease-id <value>` (required), `--reason <value>` (default ``) |
| `review` | `<repo>` | `--branch <value>` (required), `--focus <value>`, `--gate <value>`, `--plan <path>`, `--prior-review <path>`, `--protect <value>`, `--out <path>`, `--agy-session <value>`, `--effort <low\|medium\|high\|xhigh\|max>` (default `high`), `--model <value>`, `--multi-agent` or `--no-multi-agent` |
| `exec` | `<repo>` | `--instructions <path>`, `--schema <path>`, `--out <path>`, `--sandbox <readonly\|cow>` (default `readonly`), `--effort <low\|medium\|high\|xhigh\|max>`, `--model <value>`, `--session <value>`, `--agy-session <value>`, `--multi-agent`, `--prompt <path>` or `--prompt-text <value>` |
| `merge-main` | `<repo>` `<branch>` `<verified_sha>` | `--cleanup` |
| `merge-branch` | `<repo>` `<branch>` `<verified_sha>` | `--cleanup` |
| `status` | `[repo]` `[run_id]` `[slice_id]` | `--pool`, `--probe`, `--stats`, `--observer` |
| `run` | `<repo>` `<run_id>` `<slice_id>` | `--model <value>`, `--effort <low\|medium\|high>`, `--auto-stage`, `--continue`, `--note <value>` (default ``), `--findings <value>`, `--expect-round <value>`, `--max-attempts <value>`, `--fresh-session`, `--rebase-target` |
| `reverify` | `<repo>` `<run_id>` `<slice_id>` | `--auto-stage`, `--expect-round <value>`, `--note <value>` (default ``) |
| `update-spec` | `<repo>` `<run_id>` `<slice_id>` | `--patch <value>` (required) |
| `recast` | `<repo>` `<run_id>` `<slice_id>` | `--reason <value>` (default ``) |
| `land-batch` | `<repo>` `<run_id>` | `--handoff` |
| `gc` | `<repo>` | `--apply` |
<!-- END GENERATED: bbx-cli-subcommands -->

## 常用门禁与发布命令

`make gen` 从 CLI 与观测契约分别生成子命令表与 [跨语言校验器](boxes/observer_ui/sidecars/bbx_observer/observer_projection.generated.mjs)，禁止手改。`make check-fast` 用 `--check` 核对两处产物。

```bash
make gen
make check-fast
make check
./scripts/publish-release.sh
```
