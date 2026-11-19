---
name: bbx-panel
description: >-
  当用户在聊天框输入 /bbx-panel（可选附带 agile / strict / pause / resume / scan）或要求查看/切换当前项目黑盒档位、打开可视化控制台或放行严格档候选时激活此技能。
---

# Codex-Blackbox 总控台与双模实时开关面板（`/bbx-panel` · V7.0）

## 执行步骤

1. **按用户附加意图执行对应控制动作**（`<workspace>` 为当前工作区根目录）：
   - 切换为**敏捷 MVP 档**（`/bbx-panel agile`）：
     ```bash
     python3 -B ~/.gemini/config/plugins/codex-blackbox/scripts/bbx_ctl.py set-mode --workspace <workspace> --mode agile
     ```
   - 切换为**严谨契约档**（`/bbx-panel strict`，可选 `--bare-repo <bare_path>`）：
     ```bash
     python3 -B ~/.gemini/config/plugins/codex-blackbox/scripts/bbx_ctl.py set-mode --workspace <workspace> --mode strict
     ```
   - **暂停 / 恢复**当前项目（`/bbx-panel pause` 或 `/bbx-panel resume`）：
     ```bash
     python3 -B ~/.gemini/config/plugins/codex-blackbox/scripts/bbx_ctl.py <pause|resume> --workspace <workspace>
     ```
   - **立即巡检异常日志**（`/bbx-panel scan`）：
     ```bash
     python3 -B ~/.gemini/config/plugins/codex-blackbox/scripts/bbx_ctl.py scan --workspace <workspace>
     ```
   - **批准严格档冻结候选**（当用户明确同意放行当前 `C_SHA` 时）：
     ```bash
     python3 -B ~/.gemini/config/plugins/codex-blackbox/scripts/bbx_ctl.py approve-candidate --workspace <workspace> --candidate-sha <C_SHA> --b0-sha <B0_SHA>
     ```

2. **生成聊天内嵌轻卡片与右侧常驻快照 HTML，并注册为会话 Artifact**：
   ```bash
   python3 -B ~/.gemini/config/plugins/codex-blackbox/scripts/bbx_ctl.py render-ui \
     --workspace <workspace> \
     --inline-out "<Artifact Directory Path>/scratch/bbx_inline.html" \
     --pane-out "<Artifact Directory Path>/scratch/bbx_pane.html"
   ```
   使用 `read_file` 读取后调用 `write_file`（`ArtifactMetadata: {UserFacing: true, RequestFeedback: false}`）写入 `<Artifact Directory Path>/bbx_inline_card.html` 与 `<Artifact Directory Path>/bbx_side_panel.html`。

3. **在聊天回复中输出原生实时侧车入口、内嵌卡片与全局硬开关链接**：
   - 原生侧车开关胶囊：`[BBX Control](sidecar://codex-blackbox/bbx_panel/)`
   - 内嵌轻卡片：`<agent-embed src="file:///<Artifact Directory Path>/bbx_inline_card.html"></agent-embed>`
   - 全局插件开关：`[codex-blackbox](customization://codex-blackbox)`（严禁手动改写 `~/.gemini/config/config.json`）。
