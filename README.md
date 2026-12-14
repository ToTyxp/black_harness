# BBX V10（无头沙箱工兵底座 × 多黑盒协同拓扑）

BBX V10 采用 **「顶层总装 `assembly/` + 契约接缝 `contracts/` + 隔离黑盒群 `boxes/` + 极薄纯值语汇 `vocab/` + 门外双级验收」** 四层单向拓扑，经单一指针 `~/.gemini-codex-runs/releases/current` 导出正交插件包。

## 核心能力与三件套正交导出

- **`bbx-runtime`（无头沙箱工兵底座）**：主控用 `bbx branch` 创建交付分支工作树并冻结契约。`bbx work` 继承分支契约，在隔离克隆中执行单任务或并行切片并在临时检出副本中验测。`bbx review` 对干净的交付分支进行隔离审查，自动归档报告并将最新阻断报告接力给修复批次。CLI 10.5 提供 13 个子命令，宿主启动的无状态 Stdio 桥 `bbx-mcp` 暴露 11 个工具。运行时还提供 `bbx exec --sandbox readonly|cow`、`bbx status --probe`、回环代理闭锁、`codex app-server` 热池、分槽 Fail-Closed 宿主钩子与追加事实账本。
- **`bbx-conductor`（0 行 Python 纯编排规则包）**：独立导出主控宪章、派工手册、`bbx-squad-lead` 按需恢复专家、`/bbx-plan-max` 只读核验技能及审查指令模板；首锚点采用宿主原生计划 `Proceed`，尾锚点由底座钩子对 `merge-main` 返回 `force_ask` 强制人工逐次确认，可在宿主插件面板直接开关。
- **`bbx-observer`（纯只读观测侧车）**：仅通过无副作用的 `bbx status --pool` 与只读账本查询展示实时吞吐率、缓存命中率、活跃工兵与工作区批次/合流/事件列表；本体零后台常驻守护任务，事后治理与架构蓝图由仓外独立工具消费事实账本完成。

## 目录速查

- [AGENTS.md](AGENTS.md)：常驻四层工程军规、跨盒导入红线与门禁命令
- [docs/philosophy.md](docs/philosophy.md) · [docs/architecture.md](docs/architecture.md)：立项克制设计哲学、全局数据流、黑盒职责边界表与安全红线
- [.agents/notes/](.agents/notes/) · [docs/postmortem/](docs/postmortem/)：演进决策账本与逃逸事故复盘
- `vocab/` · `contracts/`：跨盒强类型 ID、布局纯值常量、领域异常 `BbxError` 及五份能力与账本契约 IR
- `boxes/`：物理隔离黑盒实现群（`boxes/security_guard`、`boxes/worktree_occ`、`boxes/codex_runner`、`boxes/fact_ledger`、`boxes/conductor`、`boxes/observer_ui`）
- `assembly/` · `scripts/`：主流程总装根 [bbx_cli.py](assembly/bbx_cli.py)、MCP 桥 [bbx_mcp.py](assembly/bbx_mcp.py)、分槽钩子 [runtime_hook.py](assembly/runtime_hook.py)、快照构建器 [build_release.py](assembly/build_release.py)、原子切流脚本 [publish-release.sh](scripts/publish-release.sh) 与静态围栏 `scripts/checks/`
- `tests/`：第 1 级单盒契约考卷 `tests/contracts/` 与第 2 级只读快照总装冒烟测试 `tests/assembly/`
- [鱼群模式探索/](鱼群模式探索/)：仓内独立隔离探索工作区（[README.md](鱼群模式探索/README.md) · [AGENTS.md](鱼群模式探索/AGENTS.md) · [2026-12-03-swarm-research.md](鱼群模式探索/docs/2026-12-03-swarm-research.md)），承载高吞吐“鱼群”派遣与确定性验证靶场探索，由静态围栏与四层主干双向隔离且不进入三件套发布包

## `bbx` 子命令参数速查（自动生成）

<!-- BEGIN GENERATED: bbx-cli-subcommands -->
| Subcommand | Operands | Options |
| --- | --- | --- |
| `branch` | `<repo>` | `--branch <value>` (required), `--base <value>`, `--plan <path>`, `--goal <value>`, `--gate <value>` (required), `--protect <value>`, `--agy-session <value>`, `--reset` |
| `work` | `<repo>` | `--branch <value>` (required), `--intent <value>`, `--verify-cmd <value>`, `--allow <value>`, `--protect <value>`, `--context-refs <value>`, `--plan <path>`, `--prior-review <path>`, `--agy-session <value>`, `--model <value>`, `--effort <low\|medium\|high\|xhigh\|max>`, `--max-attempts <value>`, `--run-id <value>`, `--slices <value>` or `--slices-file <path>` |
| `review` | `<repo>` | `--branch <value>` (required), `--focus <value>`, `--multi-agent`, `--gate <value>`, `--plan <path>`, `--prior-review <path>`, `--protect <value>`, `--out <path>`, `--agy-session <value>`, `--effort <low\|medium\|high\|xhigh\|max>`, `--model <value>` |
| `exec` | `<repo>` | `--instructions <path>`, `--schema <path>`, `--out <path>`, `--sandbox <readonly\|cow>` (default `readonly`), `--effort <low\|medium\|high\|xhigh\|max>`, `--model <value>`, `--session <value>`, `--agy-session <value>`, `--multi-agent`, `--prompt <path>` or `--prompt-text <value>` |
| `merge-main` | `<repo>` `<branch>` `<verified_sha>` | `--cleanup` |
| `merge-branch` | `<repo>` `<branch>` `<verified_sha>` | `--cleanup` |
| `status` | `[repo]` `[run_id]` `[slice_id]` | `--pool`, `--probe`, `--stats` |
| `run` | `<repo>` `<run_id>` `<slice_id>` | `--model <value>`, `--effort <low\|medium\|high\|xhigh\|max>`, `--auto-stage`, `--continue`, `--note <value>` (default ``), `--findings <value>`, `--expect-round <value>`, `--max-attempts <value>`, `--fresh-session`, `--rebase-target` |
| `reverify` | `<repo>` `<run_id>` `<slice_id>` | `--auto-stage`, `--expect-round <value>`, `--note <value>` (default ``) |
| `update-spec` | `<repo>` `<run_id>` `<slice_id>` | `--patch <value>` (required) |
| `recast` | `<repo>` `<run_id>` `<slice_id>` | `--reason <value>` (default ``) |
| `land-batch` | `<repo>` `<run_id>` | `--handoff` |
| `gc` | `<repo>` | `--apply` |
<!-- END GENERATED: bbx-cli-subcommands -->

## 仓内隔离探索工作区

- **[鱼群模式探索/](鱼群模式探索/)**：纳入本仓 Git 与 [repo-layout.json](repo-layout.json) 统一托管，但与 `vocab/`、`contracts/`、`boxes/`、`assembly/` 保持双向零导入依赖（由 [check_box_boundaries.py](scripts/checks/check_box_boundaries.py) 静态强拦）、永不进入 [build_release.py](assembly/build_release.py) 三件套只读快照，且仅改该目录时由 [route_affected_tests.py](scripts/route_affected_tests.py) 自动走轻量围栏路由；详细规范与调研基线见 [鱼群模式探索/AGENTS.md](鱼群模式探索/AGENTS.md) 与 [鱼群模式探索/README.md](鱼群模式探索/README.md)。

## 常用门禁与发布命令

```bash
make check-fast
make check
./scripts/publish-release.sh
```
