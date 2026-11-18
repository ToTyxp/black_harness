# Black-Box Atlas — 全局黑盒职责活地图（防长尾遗忘索引）

> **维护铁律**：每次立项切分新模块（`K`）或发布候选（`C`）时必须同步更新本图与下表；每次向用户发起设计确认前，必须从本表提取一句话定位头置于提问首行。

## 1. 母仓平台全局数据流简图（`codex-blackbox` V6.8）

```mermaid
flowchart LR
    B0["母仓基线 B0 (plugin/)"] --> Pub["publish-plugin-release.sh\n只读快照导出"]
    Pub --> Panel["/bbx-panel + bbx_ctl.py\n项目级软开关 & 双视图看板"]
    Pub --> Hook["plugin_hook.py\n子代理写拦截 & 本地 0600 采集"]
    Pub --> Gate["/bbx-codex + /bbx-gate\n跨仓契约黑盒门禁"]
    Hook --> Triage["triage_mailer.py (Role A)\n零原文外发分诊 & SMTP 邮件报警"]
    Triage -.-> Surgeon["/bbx-doctor + resolve_ticket.py (Role B)\n会话内主刀排障销账"]
```

## 2. 黑盒职责边界登记表

| 模块 ID (`Module ID`) | 状态 | 一句话只管什么（Core Responsibility） | 明确不管什么（Non-Goals / 防越界） | 上游输入 -> 下游输出 |
| :--- | :---: | :--- | :--- | :--- |
| `bbx-control-panel` | `🟢 已封板` | 提供右上角常驻 `BBX Control` 原生侧车实时开关（`sidecar_sdk` POST 鉴权）、`/bbx-panel` 软开关与双视图看板 | 不触碰宿主 `config.json`、不外泄 `triage.env` 密钥或原始报错文本 | `BBX Control 侧车 / /bbx-panel -> workspace_state.json + 实时面板` |
| `plugin-release-publisher` | `🟢 已封板` | 从已提交 `B0` 导出 `chmod a-w` 只读插件快照并原子切换全局软链 | 不允许发布未提交脏文件、不修改宿主 `config.json` | `母仓 refs/heads/main -> ~/.gemini/config/plugins/codex-blackbox` |
| `contract-gate-engine` | `🟢 已封板` | 跨仓提供非 `/tmp` 隔离工作树、Seatbelt 禁网禁读执行、耦合度升档与唯一 `C_SHA` CAS 门禁 | 不向外部业务仓拷贝脚本、不代修黑盒业务源码 | `契约提交 K -> 裸发布库 CAS 推进` |
| `lifecycle-telemetry-hook` | `🟢 已封板` | 受限子代理全写工具白名单硬拦截（日志故障仍 `exit 0 deny`）与本地可信 `event_id` 采集 | 不发起任何网络请求、工作区 `paused` 时停采但永不放松子代理锁 | `宿主工具/会话事件 -> 本地 0600 events/*.jsonl` |
| `scheduled-triage-mailer` | `🟢 已封板` | 完整行游标增量扫描、无异常 Diff 零 API/零邮件、严格元数据白名单 TLS 分诊与三态防重发邮件报警 | 绝不外发报错原文与本地路径、不修改任何仓库代码 | `events/*.jsonl -> inbox.jsonl (OPEN) + 报警邮件` |
| `interactive-log-surgeon` | `🟢 已封板` | 用户主动调用 `/bbx-doctor` 时凭 `event_id` 反查本地原始现场、修复母仓跑通自检并追加 `RESOLVE` | 不在后台无人值守自动改码、不直接篡改只读快照目录 | `/bbx-doctor + inbox.jsonl -> 新 B0 快照 + RESOLVE` |
