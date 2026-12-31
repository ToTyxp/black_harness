# BBX V10（BlackBox Execution）

## 软件目的与设计

BBX（BlackBox Execution）是一个**面向多 Agent 协同交互的专用 Harness**，用于系统性探索与落地多 Agent 协作的工程范式：角色分层与委派（主控、分支队长、副队长与隔离工兵如何分工）、最小一手证据交接（如何在不污染上下文的前提下跨 Agent 传递计划、接缝与审查事实）、并发写所有权与失败恢复（多 Agent 如何安全并行改同一仓库并在异常时可控中止或接管），以及确定性围栏与模型语义裁决的边界划分。

为了支撑多 Agent 交互机制持续演化而不腐化，BBX 自身采用四层单向拓扑（`assembly/ → boxes/ → contracts/ → vocab/`）切分互不可见的黑盒：盒内实现视为可随更强模型整块重写的耗材，极薄公开契约与门外双级考卷才是跨代资产。排他租约、保护围栏、沙箱凭据、门禁验测与 `main` 合入确认由确定性运行时统一兜底；信息授权、生命周期与校验作用域严格单向不逆流，观测面板永久只读，事后治理跨仓解耦，完整原则见 [设计哲学](docs/philosophy.md)。

## 核心能力

- **`bbx-runtime`** 提供无头 CLI、Stdio MCP 桥、宿主钩子和追加事实账本。队长可异步派工、等待或中止作业，在隔离检出中验测与审查。`bbx exec` 支持只读探路与副本排障，`bbx status --probe` 检查运行时。常驻 MCP 桥可在空闲时[热切到同契约快照](docs/architecture/runtime-surface.md)，宿主超时配置变更需重连。
- **`bbx-conductor`** 是零 Python 的编排规则包，提供主控规程、分支队长 `bbx-squad-lead`、副队长 `bbx-deputy-lead`、`/bbx-plan-max` 只读核验技能与审查模板。AGY 用原生 `Proceed` 确认计划，合入 `main` 时逐次请求人工确认。
- **`bbx-observer/`** 是仓库顶层独立的只读 Node.js 前端。它直接读取本机事件、分支记录和热池状态，在同一时间轴展示多仓任务，按需查看会话轨迹。只查热池可用 `bbx status --pool`。

[CLI 契约](contracts/cli/cli_contract.py) 定义 18 个子命令，其中 15 个投影为 MCP 工具，包括 11 个核心工具与 4 个恢复工具。`lead`、`recast` 和 `gc` 仅支持 CLI。

无锁宿主子代理调用 `bbx_consult` 时，省略 `repo` 或传 `.` 均使用宿主工作区。宿主应在该工作区启动 MCP 桥，切换工作区后需重连。指定其他仓库时传绝对路径。

## 在 Codex 项目中启用 BBX

macOS 本地项目可由 Codex 主控负责计划、登记分支、派遣 AGY 队长、验收与交付。每个分支用一个 AGY 通信会话联系原生队长，队长向 Codex 工兵派工。先登录 AGY，启用同一快照的 `bbx-runtime` 与 `bbx-conductor`，确认 Codex 工兵环境可用。工兵只读冻结的 Git 上下文，可按行补读。宿主根据工兵返回的编辑或切片内联的 `edits` 合成候选树并隔离验测。

```bash
~/.gemini/config/plugins/bbx-runtime/bin/bbx-codex-mode enable /path/to/repo
~/.gemini/config/plugins/bbx-runtime/bin/bbx-codex-mode status /path/to/repo
~/.gemini/config/plugins/bbx-runtime/bin/bbx-codex-mode disable /path/to/repo
```

`enable` 只在指定主工作树的 .codex/hooks.json 中合并本地钩子配置。在该项目用 Codex 的 `/hooks` 检查并信任 `SessionStart` 和 `PreToolUse`，再打开新会话。`status` 只报告本地注册和快照文件，信任状态由宿主掌握。停用或回退至不含主控钩子的快照前先运行 `disable`。源码入口为 `python3 -B scripts/codex-mode.py`，参数相同。

详见 [Codex 主控规程](boxes/conductor/prompts/CODEX.md) 和 [派工手册](boxes/conductor/rules/WORKFLOWS.md)。`bbx branch --coordinator codex` 绑定实例，`bbx lead` 启动或续接队长。子支验收核对 Git 实证，树干还须有本次通过的审查回执，树干合入 `main` 需要在本机弹窗确认。

## 架构文档与维护哲学

Agent 先读 [AGENTS.md](AGENTS.md) 和[架构总览](docs/architecture.md)，再按路由表阅读改动涉及的域文档。总览给出分层拓扑与全局红线，单域文档说明模块边界、跨盒接缝、状态不变式与验收入口。设计原则见[设计哲学](docs/philosophy.md)，取舍记录归 [.agents/notes/](.agents/notes/)，逃逸事故与防复发证据归 [docs/postmortem/](docs/postmortem/)。

`make gen` 从代码和契约生成清单，禁止手抄生成区。正文引用策略或协议常量，避免复制易变阈值。`make check-fast` 校验文档 Schema、篇幅与生成区，要求路由和域文件一一对应，每个盒、总装模块、Port、策略模块和公开 CLI 契约各由一个域认领。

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
| `consult` | `<repo>` | `--effort <low\|medium\|high\|xhigh\|max>`, `--multi-agent`, `--prompt <path>` or `--prompt-text <value>` |
| `merge-main` | `<repo>` `<branch>` `<verified_sha>` | `--cleanup` |
| `merge-branch` | `<repo>` `<branch>` `<verified_sha>` | `--cleanup` |
| `status` | `[repo]` `[run_id]` `[slice_id]` | `--pool`, `--probe`, `--stats`, `--branch <value>`, `--history` |
| `run` | `<repo>` `<run_id>` `<slice_id>` | `--model <value>`, `--effort <low\|medium\|high>`, `--auto-stage`, `--continue`, `--note <value>` (default ``), `--findings <value>`, `--expect-round <value>`, `--max-attempts <value>`, `--fresh-session`, `--rebase-target` |
| `reverify` | `<repo>` `<run_id>` `<slice_id>` | `--auto-stage`, `--expect-round <value>`, `--note <value>` (default ``) |
| `update-spec` | `<repo>` `<run_id>` `<slice_id>` | `--patch <value>` (required) |
| `recast` | `<repo>` `<run_id>` `<slice_id>` | `--reason <value>` (default ``) |
| `land-batch` | `<repo>` `<run_id>` | `--handoff` |
| `gc` | `<repo>` | `--apply` |
<!-- END GENERATED: bbx-cli-subcommands -->

## 常用门禁与发布命令

在源码仓库根目录运行 `./bbx-observer/bin/bbx-observer` 或 `make observe`，用浏览器打开终端打印的 `127.0.0.1` 地址。面板只需 Node.js，无需安装第三方包。发布脚本只导出 `bbx-runtime` 与 `bbx-conductor` 两件套快照。修改前端不触发快照切流或热池排空。

`make gen` 更新本页子命令表和[架构代码真源清单](docs/architecture.md)。`make check-fast` 只读核对两处生成区并执行静态围栏。`make check` 另验历史约束、单盒契约、只读快照总装冒烟与 Python 落盘到 Node.js 读取的跨语言契约。

```bash
make gen
make check-fast
make check
./scripts/publish-release.sh
```
