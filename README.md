# Gemini × Codex 契约黑盒全局插件与双角色日志审计母仓（V6.9 · 含常驻 `BBX Control` 真开关面板 & `/bbx-*` 总控台）

本仓库是原生 Antigravity 全局插件 **`codex-blackbox`** 的源码与验证母仓，实现：
1. **右上角常驻原生 `UI Extension` 真开关面板（`BBX Control`）+ 聊天框 `/bbx-*` 专属斜杠指令族**：基于 Antigravity 内置 `sidecar_sdk` 提供 `POST` 令牌鉴权的实时右侧控制台，无需敲命令即可在界面上直接拨动当前项目 `开启 / 暂停` 开关、一键触发日志扫描并直发 `/bbx-*` 指令；同时保留聊天框 `/bbx-panel`、`/bbx-spec`、`/bbx-codex`、`/bbx-gate`、`/bbx-plan-max`、`/bbx-doctor`；
2. **三段式隔离契约拓扑（`B0 绿色主线 -> K 契约变更分支 -> C 唯一冻结候选`）** + **只读发布快照（`~/.gemini-codex-runs/releases/<B0_sha>/`）**；
3. **双角色跨会话异常分诊邮件系统**：后台 `launchd` 定时增量巡检（无异常 Diff 时 **0 API · 0 邮件**，有异常时仅外发枚举/数值白名单且原文与路径严留本机 `0600` 日志库）+ `/bbx-doctor` 会话内主刀排障销账。

## 1. `/bbx-*` 专属斜杠指令族

| 斜杠命令 | 职责定位 | 核心入口 |
| :--- | :--- | :--- |
| **`/bbx-panel`** | 打开聊天内嵌轻卡片与右侧完整黑盒/工单控制台；支持 `pause / resume / scan` | [SKILL.md](plugin/skills/bbx-panel/SKILL.md) · [bbx_ctl.py](plugin/scripts/bbx_ctl.py) |
| **`/bbx-spec`** | 先同步黑盒职责地图与可视化看板，完成设计师问答纠偏并提交契约分支 `K` | [SKILL.md](plugin/skills/bbx-spec/SKILL.md) |
| **`/bbx-codex`** | 创建非 `/tmp` 隔离工作树，按耦合度调度 `Sol ultrafast` / `Astra max`（含超时熔断与 `resume-*`） | [codex-bridge.sh](plugin/skills/bbx-codex/scripts/codex-bridge.sh) · [worktree.sh](plugin/skills/bbx-codex/scripts/worktree.sh) |
| **`/bbx-gate`** | 净室沙箱 `fast-gate` 或双席会诊、组装唯一 `C_SHA` 并原子推进专用裸发布库 | [verify-module.sh](plugin/skills/bbx-gate/scripts/verify-module.sh) · [assemble-candidate.sh](plugin/skills/bbx-gate/scripts/assemble-candidate.sh) · [promote-candidate.sh](plugin/skills/bbx-gate/scripts/promote-candidate.sh) |
| **`/bbx-plan-max`** | 显式唤醒只读 `GPT-6.2 Astra Max (1M)` 终审实施计划 P0/P1 阻断项 | [SKILL.md](plugin/skills/bbx-plan-max/SKILL.md) |
| **`/bbx-doctor`** | 读取本地 `0600` 异常工单原现场，在母仓修复自检并追加 `RESOLVE` 发布新快照 | [SKILL.md](plugin/skills/bbx-doctor/SKILL.md) · [resolve_ticket.py](plugin/scripts/resolve_ticket.py) |

## 2. 发布快照与全量对抗自检

```bash
./scripts/publish-plugin-release.sh --enable-timer
./scripts/selftest-v6.sh
```
