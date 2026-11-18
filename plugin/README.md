# Codex Blackbox Plugin (`codex-blackbox`)

提供跨工作区统一的 **Gemini 定契约 × Codex 做受限黑盒实现** 协作流，以及**右上角常驻 `BBX Control` 实时开关面板（`UI Extension`）+ 聊天框 `/bbx-*` 高区分度总控指令 + 后台零外泄定时分诊邮件系统**。

- **右上角常驻真开关面板（`BBX Control`）**：对话窗口顶部 `+` / 扩展菜单常驻 `BBX Control`，无需打字即可实时拨动当前项目的开启/暂停开关、一键触发日志扫描或将指令直发当前对话。
- **聊天框一键总控（`/bbx-*` 专属指令族）**：在聊天输入框敲 `/bbx` 即可聚拢唤出全部 6 个专属命令：
  - `/bbx-panel`：打开聊天内嵌轻卡片与右侧常驻可视化黑盒/工单面板（支持 `/bbx-panel pause` / `resume` 单独启停当前项目，免进设置页）
  - `/bbx-spec`：立项画黑盒地图并提交契约分支 `K`
  - `/bbx-codex`：派发非 `/tmp` 隔离工作树编码（含超时熔断与会话续跑）
  - `/bbx-gate`：模块门禁验收、唯一 `C_SHA` 组装与裸发布库 CAS 发布
  - `/bbx-plan-max`：唤醒只读 `GPT-6.2 Astra Max` 审查计划
  - `/bbx-doctor`：查看异常日志收件箱并在母仓修复销账
- **全局硬开关**：在 Antigravity 插件管理页切换开关（关闭后立即停止加载全部规则、技能与钩子采集）。
- **定时邮件配置**：编辑 `~/.config/codex-blackbox/triage.env`（权限 `0600`）后运行 `publish-plugin-release.sh --enable-timer`。
