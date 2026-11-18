---
name: bbx-doctor
description: >-
  当用户输入 /bbx-doctor 或主动要求查看异常日志收件箱、处理报警邮件中的工单、排查本插件在跨项目会话中是否出现 Bug 时激活此技能。负责按本地可信 event_id 反查原始轨迹与母仓脚本源码，修复验证后追加 RESOLVE 销账并发布新只读插件快照。
---

# 协作流异常收件箱排查与母仓主刀修复（`/bbx-doctor` · Role B）

## 执行步骤

1. **读取待办异常工单与本地原始诊断**：
   - 先调用一次增量本地归拢：
     ```bash
     python3 -B ~/.gemini/config/plugins/codex-blackbox/scripts/triage_mailer.py --run-once
     ```
   - 读取当前未结单的 `OPEN` 工单及本机关联的 `local_events`（含真实 `workspace`、`transcript_path` 与 `raw_diag`）：
     ```bash
     python3 -B ~/.gemini/config/plugins/codex-blackbox/scripts/resolve_ticket.py list
     ```
2. **定位根因并在母仓独立修复**：
   - 根据 `local_events` 中的可信本地路径核对原始会话轨迹与母仓 `/Users/yangxp/Gemini_codex/plugin/` 源码。
   - **严禁直接改写 `~/.gemini-codex-runs/releases/` 只读快照**！所有代码修复必须在母仓 `/Users/yangxp/Gemini_codex`（或其隔离工作树）内完成，并运行母仓全套自检脚本 `scripts/selftest-v6.sh` 确认全绿。
3. **销账并切换新只读发布快照**：
   - 经用户确认提交母仓新基线 `B0_new` 后，调用母仓 `scripts/publish-plugin-release.sh --enable-timer <B0_new>` 原子切换全局只读插件软链。
   - 调用销账工具追加 `RESOLVE` 记录：
     ```bash
     python3 -B ~/.gemini/config/plugins/codex-blackbox/scripts/resolve_ticket.py resolve --ticket-id <tkt_id> --commit <B0_new> --note "<fix summary>"
     ```
