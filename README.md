# BBX V10（无头沙箱工兵底座 × 多黑盒协同拓扑）

BBX V10 采用 **「顶层总装 `assembly/` + 契约接缝 `contracts/` + 隔离黑盒群 `boxes/` + 极薄纯值语汇 `vocab/` + 门外双级验收」** 四层单向拓扑，经单一指针 `~/.gemini-codex-runs/releases/current` 导出正交插件包。

## 核心能力与四件套正交导出

- **`bbx-runtime`（无头沙箱工兵底座）**：`bbx work` 统一发起单任务和并行切片，在隔离克隆中执行并在临时检出副本中验测。无头 CLI 提供 10 个子命令，包括 `bbx exec --sandbox readonly|cow` 和用于健康探测的 `bbx status --probe`。由宿主启动的无状态 Stdio 桥 `bbx-mcp` 暴露 8 个 MCP 工具，无需额外运维。运行底座还提供回环代理闭锁、`codex app-server` 热池、分槽 Fail-Closed 宿主钩子与追加事实账本。
- **`bbx-conductor`（0 行 Python 纯编排规则包）**：独立导出主控宪章、派工手册、`bbx-squad-lead` 按需恢复专家、`/bbx-plan-max` 只读核验技能及审查指令模板；首锚点采用宿主原生计划 `Proceed`，尾锚点由底座钩子对 `merge-main` 触发人工确认，可在宿主插件面板直接开关。
- **`bbx-observer`（纯只读观测侧车）**：仅通过无副作用的 `bbx status --pool` 与只读账本查询展示实时吞吐率、缓存命中率、批次目标与落票进度及异常列表；本体零后台常驻守护任务。
- **`bbx-steward`（零侵入事后治理工具包）**：独立于主流程之外（不挂载为聊天常驻插件），对显式 `enable` 的目标仓提供 0-day 死代码棘轮扫雷、Explorer → Skeptic 主动减法巡检、`/grill-me` 与 `/plan` 会话流式脱水与 `.agents/notes/` 自动蒸馏归档，以及异常工单复盘与标准库 SMTP 汇总提醒。

## 目录速查

- [AGENTS.md](AGENTS.md)：常驻四层工程军规、跨盒导入红线与门禁命令
- [docs/philosophy.md](docs/philosophy.md) · [docs/architecture.md](docs/architecture.md)：立项克制设计哲学、全局数据流、黑盒职责边界表与安全红线
- [.agents/notes/](.agents/notes/) · [docs/postmortem/](docs/postmortem/)：演进决策账本与逃逸事故复盘
- `vocab/` · `contracts/`：跨盒强类型 ID、领域异常 `BbxError` 及六份能力与账本契约 IR
- `boxes/`：物理隔离黑盒实现群（`boxes/security_guard`、`boxes/worktree_occ`、`boxes/codex_runner`、`boxes/fact_ledger`、`boxes/conductor`、`boxes/observer_ui`、`boxes/posthoc_steward`）
- `assembly/` · `scripts/`：主流程总装根 [bbx_cli.py](assembly/bbx_cli.py)、事后独立总装 [steward_cli.py](assembly/steward_cli.py)、分槽钩子 [runtime_hook.py](assembly/runtime_hook.py)、快照构建器 [build_release.py](assembly/build_release.py)、原子切流脚本 [publish-release.sh](scripts/publish-release.sh) 与静态围栏 `scripts/checks/`
- `tests/`：第 1 级单盒契约考卷 `tests/contracts/` 与第 2 级只读快照总装冒烟测试 `tests/assembly/`

## `bbx` 子命令参数速查（自动生成）

<!-- BEGIN GENERATED: bbx-cli-subcommands -->
| Subcommand | Operands | Options |
| --- | --- | --- |
| `work` | `<repo>` | `--branch <value>` (required), `--goal <value>`, `--verify-cmd <value>`, `--allow <value>`, `--protect <value>`, `--context-refs <value>`, `--race <1\|2\|3>`, `--agy-session <value>`, `--model <value>`, `--effort <value>`, `--max-attempts <value>`, `--head-start-sec <value>`, `--run-id <value>`, `--intent <value>` or `--slices <value>` or `--slices-file <path>` |
| `exec` | `<repo>` | `--instructions <path>`, `--schema <path>`, `--out <path>`, `--sandbox <readonly\|cow>` (default `readonly`), `--effort <value>`, `--model <value>`, `--session <value>`, `--agy-session <value>`, `--multi-agent`, `--prompt <path>` or `--prompt-text <value>` |
| `merge-main` | `<repo>` `<branch>` `<verified_sha>` | `--cleanup` |
| `status` | `[repo]` `[run_id]` `[slice_id]` | `--pool`, `--probe`, `--stats` |
| `run` | `<repo>` `<run_id>` `<slice_id>` | `--model <value>`, `--effort <value>`, `--auto-stage`, `--continue`, `--note <value>` (default ``), `--findings <value>`, `--expect-round <value>`, `--max-attempts <value>`, `--race <1\|2\|3>`, `--fresh-session`, `--rebase-target` |
| `reverify` | `<repo>` `<run_id>` `<slice_id>` | `--auto-stage`, `--expect-round <value>`, `--note <value>` (default ``) |
| `update-spec` | `<repo>` `<run_id>` `<slice_id>` | `--patch <value>` (required) |
| `recast` | `<repo>` `<run_id>` `<slice_id>` | `--reason <value>` (default ``) |
| `land-batch` | `<repo>` `<run_id>` | `--cleanup`, `--handoff` |
| `gc` | `<repo>` | `--apply` |
<!-- END GENERATED: bbx-cli-subcommands -->

## 常用门禁与发布命令

```bash
make check-fast
make check
./scripts/publish-release.sh
```
