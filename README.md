# BBX V10（无头沙箱工兵底座 × 多黑盒协同拓扑）

BBX V10 采用 **「顶层总装 `assembly/` + 契约接缝 `contracts/` + 隔离黑盒群 `boxes/` + 极薄纯值语汇 `vocab/` + 门外双级验收」** 四层单向拓扑，经单一指针 `~/.gemini-codex-runs/releases/current` 导出正交插件包。

## 核心能力与三件套正交导出

- **`bbx-runtime`（无头沙箱工兵底座）**：承载三级 Git 工作树与乐观并发控制（`child-create`、`batch-init`、`run`、`land-batch`、`merge-main`）、macOS `sandbox-exec` 验测、回环代理闭锁、常驻 `codex app-server` 热池、通用沙箱执行口 `bbx exec --sandbox readonly|cow`、分槽 Fail-Closed 宿主钩子与追加事实账本，零编排提示词耦合。
- **`bbx-conductor`（0 行 Python 纯编排规则包）**：独立导出主控宪章、派工手册、`bbx-squad-lead` 按需恢复专家、`/bbx-plan-max` 只读核验技能及审查指令模板；首锚点采用宿主原生计划 `Proceed`，尾锚点由底座钩子对 `merge-main` 触发人工确认，可在宿主插件面板直接开关。
- **`bbx-observer`（纯只读观测侧车）与 `triage-alerter`**：侧车仅通过无副作用的 `bbx status --pool` 与只读账本查询展示实时吞吐率、缓存命中率、批次进度与异常列表；后台分诊报警独立消费零路径脱敏白名单并支持工单销账。

## 目录速查

- [AGENTS.md](AGENTS.md)（软链 `CLAUDE.md`）：常驻四层工程军规、跨盒导入红线与门禁命令
- [docs/architecture.md](docs/architecture.md)：全局数据流、黑盒职责边界表与安全红线
- [.agents/notes/README.md](.agents/notes/README.md) · [docs/postmortem/README.md](docs/postmortem/README.md)：演进决策账本与逃逸事故复盘
- `vocab/` · `contracts/`：跨盒强类型 ID、领域异常 `BbxError` 及五份能力与账本契约 IR
- `boxes/`：物理隔离黑盒实现群（`boxes/security_guard`、`boxes/worktree_occ`、`boxes/codex_runner`、`boxes/fact_ledger`、`boxes/conductor`、`boxes/observer_ui`、`boxes/triage_alerter` 及待激活试验舱 `boxes/exp_patrol`）
- `assembly/` · `scripts/`：唯一总装根 [bbx_cli.py](assembly/bbx_cli.py)、分槽钩子 [runtime_hook.py](assembly/runtime_hook.py)、快照构建器 [build_release.py](assembly/build_release.py)、原子切流脚本 [publish-release.sh](scripts/publish-release.sh) 与静态围栏 `scripts/checks/`
- `tests/`：第 1 级单盒契约考卷 `tests/contracts/` 与第 2 级只读快照总装冒烟测试 `tests/assembly/`

## `bbx` 子命令参数速查（自动生成）

<!-- BEGIN GENERATED: bbx-cli-subcommands -->
| Subcommand | Operands | Options |
| --- | --- | --- |
| `child-create` | `<repo>` `<branch>` | — |
| `batch-init` | `<repo>` | `--branch <value>` (required), `--goal <value>` (required), `--run-id <value>`, `--slices <value>` or `--slices-file <path>` |
| `run` | `<repo>` `<run_id>` `<slice_id>` | `--tier <value>` (default `sol`), `--auto-stage`, `--continue`, `--note <value>` (default ``), `--findings <value>`, `--expect-round <value>` |
| `reverify` | `<repo>` `<run_id>` `<slice_id>` | `--auto-stage`, `--expect-round <value>`, `--note <value>` (default ``) |
| `update-spec` | `<repo>` `<run_id>` `<slice_id>` | `--patch <value>` (required) |
| `stage` | `<repo>` `<run_id>` `<slice_id>` | `--cleanup` |
| `recast` | `<repo>` `<run_id>` `<slice_id>` | `--reason <value>` (default ``) |
| `land-batch` | `<repo>` `<run_id>` | `--cleanup` |
| `merge-main` | `<repo>` `<branch>` `<verified_sha>` | `--cleanup` |
| `exec` | `<repo>` | `--prompt <path>` (required), `--instructions <path>`, `--schema <path>`, `--out <path>`, `--sandbox <readonly\|cow>` (default `readonly`), `--effort <value>`, `--model <value>`, `--session <value>` |
| `probe` | — | `--stats` |
| `status` | `[repo]` `[run_id]` `[slice_id]` | `--pool` |
| `gc` | `<repo>` | `--apply` |
<!-- END GENERATED: bbx-cli-subcommands -->

## 常用门禁与发布命令

```bash
make check-fast
make check
./scripts/publish-release.sh
```
