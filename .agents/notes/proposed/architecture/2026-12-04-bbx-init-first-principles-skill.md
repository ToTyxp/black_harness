# `/bbx-init` 跨语言第一性原理仓库治理规划技能

Status: proposed

## Context

文档独立接入已由[单独决策](../../implemented/process/2026-12-12-bbx-init-documents.md)落实。本提案保留跨语言工程治理讨论，双档门禁和巡检握手不属于文档接入。

将任意目标仓库按 BBX 工程哲学整理（边界诊断、文档收口、双档门禁接入）是高频动作，但不同体量与语言的项目不能机械套用 BBX 自身的四层目录或全量依赖注入。该提案沉淀 `/bbx-init` 技能的已收敛架构方案，当前暂停等待仓外 `repo-steward` 事后巡检握手边界定案后再合拢落盘。

## Proposal

1. **零耦合单一真源与全局软链暴露**：技能真源计划落于本仓 .agents/skills/bbx-init/SKILL.md（`.agents` 已在 [repo-layout.json](../../../../repo-layout.json) 允许目录内），并通过 `~/.gemini/config/skills/bbx-init` 符号链接向 Antigravity 全局暴露 `/bbx-init` 斜杠命令。不修改 `boxes/conductor/`、`assembly/` 或发布快照，关停 `bbx-conductor` 时仍可独立使用。
2. **以四条跨语言第一性原理替代分档样板**：技能本体保持单文件高抽象，不附带按既有案例命名的分档参考表，以四条生成式不变量裁决任意仓库方案：① 减法前置、净收益边界与唯一真源（区分为证实的物理硬接缝与投机复用，净收益不足则原地守界不做无意义目录搬家）；② 强因果主干、零写观测与显式写控制面三权正交；③ 上下文经济学与信息生命周期三层分流（必接底线 A：统一收口薄常驻文档 `AGENTS.md`/`README.md`/`docs/architecture.md`，局部动机入原子提交，`.agents/notes/` 与 `docs/postmortem/` 按需启用，个人三件套走 `git rev-parse --git-path info/exclude` 本地隔离）；④ 事前确定性双档门禁与可整块重写验收（必接底线 B：`Makefile` 薄委托 `make check-fast` 静态快检与 `make check` 门外契约/装配验收，严禁向目标仓事前主干塞入死代码棘轮或历史债务脚手架）。
3. **强制只读规划守门员三步闭环**：① 无锁只读实证证伪（使用 `git --no-optional-locks -c core.fsmonitor=false` 等只读探查测绘真实依赖图与运行时接缝，审批前严禁执行有写副作用的命令，主动劝退过度拆分）；② 逐题 `ask_question` 正交价值访谈（代码可推导事实不问、每次单问）；③ 一次性输出闭环 Plan 工件（`RequestFeedback: true`）并强制停靠，收到宿主 `Proceed` 或明确批准前严禁改动目标仓任何文件。
4. **待合拢接缝（仓内无状态插座 ↔ 仓外事后巡检握手）**：目标仓入 Git 仅保留无状态标准 `Makefile` 插座；待 `repo-steward` 事后边界定型后，在方案中补齐可选的本机仓外一键注册与 `.steward-issues` 本地 `info/exclude` 软链挂载握手，实现零污染接入。

## Alternatives considered

- **将 `/bbx-init` 放入 `boxes/conductor/skills/`**：会把通用的跨仓库治理技能与 `bbx-conductor` 启停及 BBX 运行时快照发布强绑定，且关闭 `bbx-conductor` 后无法在普通仓库唤起，故否决。
- **按 `repo-steward` / `yxp_learn-pi` / `bbx` 拆出 `L0~L3` 分档参考表**：抽象层级过低且过拟合具体个例，容易诱导智能体照表强套目录结构，故砍掉分档参考目录并收敛为单文件四条第一性原理。
- **在 `/bbx-init` 中直接给目标仓内置历史棘轮与死代码巡检脚手架**：混淆事前合入阻断与事后离线治理边界，增加目标仓维护负担且违背 [docs/philosophy.md](../../../../docs/philosophy.md) 的事后正交原则，故剥离至仓外可选握手。
