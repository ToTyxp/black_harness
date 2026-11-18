# Gemini × Codex 契约黑盒全局插件与双角色日志审计母仓（V6.1 定型版）

本仓库是原生 Antigravity 全局插件 **`codex-blackbox`** 的源码与验证母仓，实现：
1. **三段式隔离契约拓扑（`B0 绿色主线 -> K 契约变更分支 -> C 唯一冻结候选`）**；
2. **原生全局一键开关 + 只读发布快照（`~/.gemini-codex-runs/releases/<B0_sha>/`）**，零自定义包装 CLI、零脚本拷贝即可在任意外部项目直接使用，关闭插件后全机（含母仓自身）零规则泄漏、零后台采集；
3. **双角色跨会话异常分诊邮件系统**：后台 `launchd` 定时增量巡检（无异常 Diff 时 **0 API · 0 邮件**，有异常时仅外发枚举/数值白名单且原文与路径严留本机 `0600` 日志库）+ 用户主动发起会话由 `log-surgeon` 技能主刀定位、修复母仓并发布新只读快照。

## 1. 四大战位与审慎评审矩阵（全员 `1M` 上下文）

| 角色 | 模型与档位 | 触发与门禁规则 |
| :--- | :--- | :--- |
| **日常编码主力** | `gpt-6.2-sol` (`xhigh` + `ultrafast` + `1M`) | `S <= 1` 且 `Ce <= 2` 且 `I <= 2`；平时单模块走 `fast-gate`（隔离实跑单测 + 硬编码零告警）极速直通 |
| **攻坚编码主力** | `gpt-6.2-astra` (`max` + `1M`) | `S == 2` 或 `Ce >= 3` 或 `I >= 3`，或 `Sol` 重铸后升档（自动记入升档账本并强制要求 `dual-judge`） |
| **重装双盲评委** | `gpt-6.2-astra (xhigh, 1M)` × `Gemini 4 Carbon (High, 1M)` | **审慎触发**：仅用于 ① `Astra`/升档核心模块；② 改动公共地基；③ 阶段里程碑合龙候选 `C` 或用户点名深审 |
| **显式 `/plan` 终审** | `gpt-6.2-astra` (`max` + `read-only` + `1M`) | **仅限显式 `/plan` 模式且经人工拍板同意后调用**（最多 2 轮清零 P0/P1） |

## 2. 目录结构与发布巡检命令

- **插件资产根目录**：[plugin/plugin.json](plugin/plugin.json)、[plugin/hooks.json](plugin/hooks.json)、[plugin/rules/GEMINI.md](plugin/rules/GEMINI.md)、[plugin/rules/AGENTS.md](plugin/rules/AGENTS.md)
- **核心契约门禁**：[codex-bridge.sh](plugin/skills/codex-dispatch/scripts/codex-bridge.sh)、[worktree.sh](plugin/skills/codex-dispatch/scripts/worktree.sh)、[run-readonly-check.sh](plugin/skills/diff-dedup-review/scripts/run-readonly-check.sh)、[verify-module.sh](plugin/skills/diff-dedup-review/scripts/verify-module.sh)、[assemble-candidate.sh](plugin/skills/diff-dedup-review/scripts/assemble-candidate.sh)、[prepare-candidate.sh](plugin/skills/diff-dedup-review/scripts/prepare-candidate.sh)、[promote-candidate.sh](plugin/skills/diff-dedup-review/scripts/promote-candidate.sh)
- **双角色日志系统**：[plugin_hook.py](plugin/scripts/plugin_hook.py)、[telemetry_store.py](plugin/scripts/telemetry_store.py)、[triage_mailer.py](plugin/scripts/triage_mailer.py)、[resolve_ticket.py](plugin/scripts/resolve_ticket.py)、[log-surgeon/SKILL.md](plugin/skills/log-surgeon/SKILL.md)
- **发布只读快照与启用定时巡检**：
  ```bash
  ./scripts/publish-plugin-release.sh --enable-timer
  ```
- **运行全量对抗与端到端自检**：
  ```bash
  ./scripts/selftest-v6.sh
  ```

## 3. TODO（低优先级演进备忘）

- [ ] **[Low Priority]** 建立更直观、可交互的黑盒职责全景可视化方案，进一步解决超大规模长尾项目中的人类上下文遗忘问题。
