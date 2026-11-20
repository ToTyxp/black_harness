---
name: bbx-panel
description: >-
  当用户输入 /bbx-panel，或要求打开 BBX Control、暂停或恢复当前项目、巡检异常日志时使用此技能。
---

# BBX Control（`/bbx-panel`）

## 执行步骤

1. 按用户请求执行对应的控制动作。`<workspace>` 为当前工作区根目录。直接输入 `/bbx-panel` 时跳到第 2 步。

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
