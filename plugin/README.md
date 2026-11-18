# Codex Blackbox Plugin (`codex-blackbox`)

提供跨工作区统一的 **Gemini 定契约 × Codex 做受限黑盒实现** 协作流，以及**后台定时无敏分诊发信 + 会话内主刀排障**日志系统。

- **全局启停**：直接在 Antigravity 插件管理页切换开关（实时生效，关闭后立即停止加载全部规则、技能与日志采集钩子）。
- **只读发布快照**：全局插件目录链接至 `~/.gemini-codex-runs/releases/<B0_sha>/` 只读快照，母仓开发中未发布的改动不会污染其他正在运行的项目。
- **定时邮件配置**：编辑 `~/.config/codex-blackbox/triage.env`（权限 `0600`）后运行 `publish-plugin-release.sh --enable-timer`。
