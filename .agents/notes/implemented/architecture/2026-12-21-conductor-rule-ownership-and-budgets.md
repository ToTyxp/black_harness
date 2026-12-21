# Conductor 编排规则去重、唯一归属与篇幅预算收敛

Status: implemented

## Decision

`boxes/conductor/` 随 `bbx-conductor` 插件独立导出至外部目标仓库，因此插件内所有规程与提示词严禁反向链接本仓 [docs/architecture/security-guard.md](../../../../docs/architecture/security-guard.md) 等仓内文档。[文档检查器](../../../../scripts/checks/check_docs_and_notes.py) 对 `boxes/conductor/` 前缀文档收紧 `local-link` 解析基准至 `boxes/conductor/` 包根以拦截跨包逃逸链接，同时跳过通用示例路径的本仓 `inline-path` 校验。[预算清单](../../../../doc-budgets.json) 纳管 7 份插件规程的行数与词数上限，并通过 `md-wrap` 与 `concrete-terms` 防止膨胀回流。

按加载时机与读者职责将编排事实收敛为单归属分层：AGY 每回合常驻的 [GEMINI.md](../../../../boxes/conductor/rules/GEMINI.md) 与 Codex 根会话的 [CODEX.md](../../../../boxes/conductor/prompts/CODEX.md) 仅保留主控决策边界与三入口各自的修复轮次上限；按需手册 [WORKFLOWS.md](../../../../boxes/conductor/rules/WORKFLOWS.md) 唯一承载高危确认命令清单、PAP/PIP/PDP/PEP 排障、14 MCP 与 17 CLI 映射示例、热池 `12` 写工兵 / `16` 总回合槽位容量上限、异常恢复与 PR 审阅摘要模板，并裁去运行时内部锁序、WAL 与三态审查路由算法复述；分支队长独立加载的 [bbx-squad-lead.md](../../../../boxes/conductor/agents/bbx-squad-lead.md) 唯一承载完整四步拆片法、1 条 `--slices` CLI 示例与委派窃取闭环，保留无手册上下文时的现场红线并删去与 MCP Schema 重复的 JSON 代码块；`plan_audit` 模型示例迁归按需技能 [SKILL.md](../../../../boxes/conductor/skills/bbx-plan-max/SKILL.md)。[守卫 SSOT 检查](../../../../scripts/checks/check_guard_ssot.py)、[审查 SSOT 检查](../../../../scripts/checks/check_review_ssot.py) 与 [模型策略检查](../../../../scripts/checks/check_model_policy.py) 同步收敛为仅校验各自唯一归属文档并拦截回流。

## Alternatives considered

- **在 `boxes/conductor/` 中建立公共片段并在构建期拼接规则正文**。多入口规程的阅读视角与加载时机不同，机械拼接会迫使常驻上下文吞入按需排障细则，同时增加插件导出装配复杂度；改为按职责单归属与互相链接，既保持每份源文件可独立阅读，又消除了重复维护。
- **从 `WORKFLOWS.md` 直接链接本仓 `docs/architecture/` 替代冗余说明**。`bbx-conductor` 插件打包导出到外部项目时不携带主仓 `docs/`，回链主仓路径会在外部工作区形成断链；改为仅裁剪与调用方决策无关的运行时内部机理，并用 `check_docs_and_notes.py` 在插件包根做物理边界校验。
