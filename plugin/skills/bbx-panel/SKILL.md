---
name: bbx-panel
description: >-
  当用户在聊天框输入 /bbx-panel（可选附带 pause / resume / scan）或要求查看/切换当前项目契约黑盒状态、打开可视化控制台看板时激活此技能。支持直接唤起原生常驻侧车开关面板 BBX Control、聊天内嵌轻卡片与单项目实时启停。
---

# Codex-Blackbox 总控台与原生实时开关面板（`/bbx-panel`）

## 执行步骤

1. **按用户附加意图执行对应控制动作**（`<workspace>` 为当前工作区根目录）：
   - 若用户要求**暂停当前项目**（如 `/bbx-panel pause` 或“暂停本项目黑盒”）：
     ```bash
     python3 -B ~/.gemini/config/plugins/codex-blackbox/scripts/bbx_ctl.py pause --workspace <workspace>
     ```
   - 若用户要求**恢复当前项目**（如 `/bbx-panel resume` 或“恢复本项目黑盒”）：
     ```bash
     python3 -B ~/.gemini/config/plugins/codex-blackbox/scripts/bbx_ctl.py resume --workspace <workspace>
     ```
   - 若用户要求**立即巡检异常日志**（如 `/bbx-panel scan`）：
     ```bash
     python3 -B ~/.gemini/config/plugins/codex-blackbox/scripts/bbx_ctl.py scan --workspace <workspace>
     ```

2. **生成聊天内嵌轻卡片与右侧常驻快照 HTML，并注册为会话 Artifact**：
   - 调用渲染器在 `<Artifact Directory Path>/scratch/` 下生成两份实时自包含 HTML：
     ```bash
     python3 -B ~/.gemini/config/plugins/codex-blackbox/scripts/bbx_ctl.py render-ui \
       --workspace <workspace> \
       --inline-out "<Artifact Directory Path>/scratch/bbx_inline.html" \
       --pane-out "<Artifact Directory Path>/scratch/bbx_pane.html"
     ```
   - 使用 `read_file` 读取上述两份 HTML 后，调用原生 `write_file`（附带 `ArtifactMetadata: {UserFacing: true, RequestFeedback: false}`）分别写入：
     - `<Artifact Directory Path>/bbx_inline_card.html`
     - `<Artifact Directory Path>/bbx_side_panel.html`

3. **在聊天回复中同时输出原生常驻实时开关侧车入口、内嵌卡片与全局硬开关链接**：
   - 附上原生 `UI Extension` 实时拨动开关面板胶囊（点击直接在右侧打开真·实时开关面板，亦可在对话右上角 `+` / 扩展菜单随时打开）：
     `[BBX Control](sidecar://codex-blackbox/bbx_panel/)`
   - 正文内嵌聊天轻卡片：
     `<agent-embed src="file:///<Artifact Directory Path>/bbx_inline_card.html"></agent-embed>`
   - 附上全局插件总开关 `[codex-blackbox](customization://codex-blackbox)`（严禁手动改写 `~/.gemini/config/config.json`）。
