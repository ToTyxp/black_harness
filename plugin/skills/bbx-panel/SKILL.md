---
name: bbx-panel
description: >-
  当用户输入 /bbx-panel，或口头要求启动 BBX、打开 BBX、打开 BBX Control、暂停或恢复当前项目、巡检异常日志时使用此技能。优先指代 codex-blackbox 控制台，勿与工作区内 BBX 前缀业务仓库的本地服务混淆。
---

# BBX Control（`/bbx-panel`）

面板可查看当前工作区的 `Autopilot` 状态。用 `/bbx-auto [on|off]` 控制全自动推荐模式。

## 执行步骤

1. 按用户请求执行对应的控制动作。`<workspace>` 为当前工作区根目录。
   - 直接输入 `/bbx-panel` 或要求「打开 BBX / 打开 BBX Control」时，直接跳到第 2 步渲染控制台（即使当前已是 `active` 也必须展示面板，不得因状态已启用而静默跳过）。
   - 口头要求「启动 BBX / 恢复 BBX」时，先执行 `resume` 确保处于 `active`，再继续执行第 2、3 步展示面板；除非用户明确指定某个本地端口或业务 Web 服务，否则一律按 `BBX Control` 处理，不探查同名业务仓库进程。

   | 命令 | 动作 |
   | --- | --- |
   | `/bbx-panel pause` | 暂停当前项目 |
   | `/bbx-panel resume` | 恢复当前项目 |
   | `/bbx-panel scan` | 立即巡检异常日志 |

   将 `<action>` 替换为 `pause`、`resume` 或 `scan`。

   ```bash
   python3 -B ~/.gemini/config/plugins/codex-blackbox/scripts/bbx_ctl.py <action> --workspace "<workspace>"
   ```

2. 生成聊天内嵌卡片与右侧面板快照，注册为会话 Artifact。
   ```bash
   python3 -B ~/.gemini/config/plugins/codex-blackbox/scripts/bbx_ctl.py render-ui \
     --workspace "<workspace>" \
     --inline-out "<Artifact Directory Path>/scratch/bbx_inline.html" \
     --pane-out "<Artifact Directory Path>/scratch/bbx_pane.html"
   ```
   使用 `read_file` 读取后调用 `write_file`（`ArtifactMetadata: {UserFacing: true, RequestFeedback: false}`）写入 `<Artifact Directory Path>/bbx_inline_card.html` 与 `<Artifact Directory Path>/bbx_side_panel.html`。

3. 在回复中提供实时控制台、内嵌卡片与插件设置入口。

   - 实时控制台使用 `[BBX Control](sidecar://codex-blackbox/bbx_panel/)`。
   - 内嵌卡片使用 `<agent-embed src="file:///<Artifact Directory Path>/bbx_inline_card.html"></agent-embed>`。
   - 插件设置使用 `[codex-blackbox](customization://codex-blackbox)`。
