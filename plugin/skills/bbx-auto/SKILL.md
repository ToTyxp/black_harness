---
name: bbx-auto
description: >-
  当用户输入 /bbx-auto [on|off]，或要求查询、开启或关闭当前工作区的 BBX 全自动推荐模式时使用此技能。
---

# BBX 全自动推荐（`/bbx-auto`）

工作区的 `Autopilot` 默认状态由 `guards/defaults.py` 配置。可用 `/bbx-auto on`、`/bbx-auto off` 或 `BBX Control` 面板设置当前工作区的状态。

1. 将 `<workspace>` 替换为当前工作区根目录。`/bbx-auto` 无参数时用 `toggle`，`/bbx-auto on` 用 `on`，`/bbx-auto off` 用 `off`。仅查询状态时用 `status`。

   ```bash
   python3 -B ~/.gemini/config/plugins/codex-blackbox/runtime/bbx.py autopilot "<workspace>" --state <toggle|on|off|status>
   ```

2. 按命令返回报告 `Autopilot` 的实际状态。用户需要看面板时，按 `/bbx-panel` 的渲染步骤展示状态。
3. 开启后保留首尾双锚点。开工前须等用户点击 `Proceed` 或明确下达开工指令。经子分支 `merge-main` 合入主干的交付，验收后须先总结改动和实测，再等用户明确确认 `verified_sha` 才能合入主干。两次确认之间，主控可自动采纳中间提问中唯一标有 `(Recommended)` 的选项。是否启动 Codex 编队的分流确认、跨盒复用、地图文档升级、业务源码原地直改的可选 commit 询问及其他需要用户拍板的事项均不挂 `(Recommended)`，仍交用户本人确认。
