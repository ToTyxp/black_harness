# BBX (`codex-blackbox` V9.0)

原生 Antigravity 全局黑盒编队总控插件母仓：以 **纯 Python 统一内核（`bbx.py`）+ 「主（`main`）→ 子（`feat/*`）→ 孙（`wt-*`）」三级分支隔离 + OCC 乐观直发与按需队长接盘** 驱动 `Chief Architect` 与隔离工兵并行交付。

## 核心特性

- **正交轻重分流与 OCC 乐观直发**：BBX 安全围栏、地图与遥测底座常驻，主控单线常规小需求、文档（含 `/bbx-map`）与配置默认原地直改免建子工作区；仅在派 Codex 编队（或按需零切片避让并窗同文件冲突）时启用「主 → 子 → 孙」三级分支隔离。无须预提交骨架的批次获批后可直接 `bbx.py batch-init` 自动建/复用子工作区并冻结切片与 `verify_cmd`，随后后台并发 `bbx.py run --auto-stage`，先过 `git_fence` 再于 macOS `sandbox-exec` 断网只读沙箱真跑 `verify_cmd`，真绿直接落票清理（零子智能体开销），异常或陌生探路才按需唤起 `bbx-squad-lead` 接盘；经子分支合回主干的 `bbx.py merge-main` 纯快进必经人工确认。
- **不可变 JSONL 账本 + Commit Trailers + 薄工兵适配器**：以 `.git/bbx/runs/<run_id>.jsonl` 与 `BBX-Run / BBX-Slice / BBX-Round` 提交尾部标签取代碎片账本与官僚回执；协议层去 Codex 硬绑定（`backend` + 不透明 `session_id`），工兵实现隔离在 `bbx_adapters.py`。
- **极简控制面、轻量拓扑接口地图与灵活审查**：常驻 `BBX Control` 侧车聚焦 `active / paused` 二态启停、首尾双锚点 `Autopilot` 开关与分层黑盒总图；`bbx.py atlas` 按需投影跨盒拓扑与公开接口签名生成非强制复用提醒；`/bbx-plan-max` 保持原地只读审计划，`bbx.py review --mode reviewer` 支持在一次性 APFS CoW 隔离副本中真跑验测并通过 `--model` 自由选用任意 Codex 模型。

## 人工斜杠入口

| 命令 | 用途 | 入口 |
| :--- | :--- | :--- |
| **`/bbx-panel`** | 打开 `BBX Control` 面板（兼容口令「启动/打开 BBX」），切换 `pause / resume`、`Autopilot` 并只读查看状态 | [SKILL.md](plugin/skills/bbx-panel/SKILL.md) · [bbx_ctl.py](plugin/scripts/bbx_ctl.py) |
| **`/bbx-auto`** | 查询或切换工作区首尾双锚点全自动推荐模式（**默认 `on`**，可用 `/bbx-auto off` 按工作区关闭；保留计划 `Proceed` 与 `merge-main` 确认） | [SKILL.md](plugin/skills/bbx-auto/SKILL.md) · [defaults.py](plugin/guards/defaults.py) |
| **`/bbx-map`** | 诊断并将旧仓库一键升级对齐至新版黑盒拓扑与公开接口地图（同步架构文档与面板缓存） | [SKILL.md](plugin/skills/bbx-map/SKILL.md) · [atlas_interfaces.py](plugin/scripts/atlas_interfaces.py) |
| **`/bbx-plan-max`** | 按需唤醒只读单席核验实施计划（`🔴 feasibility_gaps` + `🔵 horizon_tradeoffs`） | [SKILL.md](plugin/skills/bbx-plan-max/SKILL.md) · [bbx.py](plugin/runtime/bbx.py) |

## 模型继承机制

- **`bbx-squad-lead` 继承主会话模型**：规程中将按需接盘的编队队长角色统称为「Carbon 队长」，但 Antigravity 自定义子智能体（`agents/*.md`）不支持在 Frontmatter 中锁定具体模型名，`invoke_subagent` 默认按 `Model: "inherit"` 继承主会话当前选中的模型（如 Carbon、Neon 等）。
- **非 Carbon 主控同样正常启动与派工**：底层编码与只读审查始终由 `bbx.py` / `bbx_adapters.py` 调度后台常驻池中的 Codex Sol 与 Astra，不受主会话模型限制；常规切片走 OCC 直发零子智能体消耗，仅按需唤起 `bbx-squad-lead` 接盘时消耗当前主会话所选模型额度。

## 目录速查

- [AGENTS.md](AGENTS.md)（软链 `CLAUDE.md`）：常驻工程军规、一事实一归属导航与门禁入口
- [docs/architecture.md](docs/architecture.md)：全局数据流、黑盒职责边界表与全局红线
- [.agents/notes/README.md](.agents/notes/README.md) · [docs/postmortem/README.md](docs/postmortem/README.md)：演进决策账本与逃逸事故复盘
- `plugin/`：随快照发布的规则（`GEMINI.md` / `WORKFLOWS.md` / `REPO_HYGIENE.md`）、统一安全围栏（`plugin/guards/`）、纯 Python 核心运行库（`plugin/runtime/bbx.py` / `bbx_rounds.py` / `bbx_delivery.py` / `bbx_review.py` / `bbx_git.py` / `bbx_ledger.py` / `bbx_retries.py` / `bbx_hygiene_cursor.py` / `bbx_adapters.py`）、脚本（`plugin/scripts/`）与侧车（`plugin/sidecars/`）
- `scripts/`：仓库门禁与单向棘轮 `scripts/checks/`、CLI 生成器 [gen_cli_reference.py](scripts/gen_cli_reference.py)、每日离线减法巡检 [simplification_patrol.py](scripts/simplification_patrol.py)、V9 全量自检 [selftest-v9.sh](scripts/selftest-v9.sh)、抓包合规审计 [bbx-capture-audit.py](scripts/bbx-capture-audit.py) 与只读快照发布回滚器 [publish-plugin-release.sh](scripts/publish-plugin-release.sh)
- `tests/`：Python 单元、治理门禁、沙箱对照与端到端契约回归测试套件

## `bbx.py` 子命令参数速查（自动生成）

<!-- BEGIN GENERATED: bbx-cli-subcommands -->
| Subcommand | Operands | Options |
| --- | --- | --- |
| `child-create` | `<repo>` `<branch>` | — |
| `batch-init` | `<repo>` | `--branch <value>` (required), `--goal <value>` (required), `--run-id <value>`, `--slices <value>` or `--slices-file <path>` |
| `run` | `<repo>` `<run_id>` `<slice_id>` | `--backend <value>`, `--tier <value>` (default `sol`), `--auto-stage`, `--continue`, `--note <value>` (default ``), `--findings <value>`, `--expect-round <value>` |
| `reverify` | `<repo>` `<run_id>` `<slice_id>` | `--auto-stage`, `--expect-round <value>`, `--note <value>` (default ``) |
| `update-spec` | `<repo>` `<run_id>` `<slice_id>` | `--patch <value>` (required) |
| `stage` | `<repo>` `<run_id>` `<slice_id>` | `--cleanup` |
| `recast` | `<repo>` `<run_id>` `<slice_id>` | `--reason <value>` (default ``) |
| `land-batch` | `<repo>` `<run_id>` | `--cleanup` |
| `merge-main` | `<repo>` `<branch>` `<verified_sha>` | `--cleanup` |
| `review` | `<repo>` | `--prompt <path>` (required), `--out <path>`, `--mode <value>` (default `reviewer`), `--effort <value>`, `--model <value>`, `--session <value>`, `--backend <value>` (default `codex`) |
| `atlas` | `<repo>` | `--scope <value>`, `--diagnose`, `--refresh`, `--json`, `--out <path>` |
| `autopilot` | `<repo>` | `--state <on\|off\|toggle\|status>` (default `toggle`) |
| `probe` | — | `--backend <value>` (default `codex`), `--stats` |
| `status` | `<repo>` `[run_id]` `[slice_id]` | — |
| `gc` | `<repo>` | `--apply` |
| `retry-report` | — | `--repo <path>`, `--days <value>`, `--since <value>`, `--until <value>`, `--json`, `--out <path>` |
<!-- END GENERATED: bbx-cli-subcommands -->

## 常用验证与发布

```bash
# 1. 秒级纯文件树静态门禁与全量验收（含历史棘轮、全量单测、快照回滚自检与抓包合规排练）
make check-fast
make check

# 2. 子分支验收获批合入 main 后，排空旧池、导出只读快照并原子热切换全局插件（支持 --rollback <sha>）
./scripts/publish-plugin-release.sh --enable-timer
make install-patrol
```
