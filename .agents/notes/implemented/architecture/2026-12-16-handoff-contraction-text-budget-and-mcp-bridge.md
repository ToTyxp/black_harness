# 交接契约收紧、双端文本预算原语与无损热切 MCP 桥

Status: implemented

## Decision

跨层与跨进程通信锁定两条官道：[contracts/cli/](../../../../contracts/cli/) 与 [contracts/ports/](../../../../contracts/ports/) 强类型契约，以及 Codex 官方 JSON-RPC 协议与任务信封。MCP 回执在 [receipt_contract.py](../../../../contracts/cli/receipt_contract.py) 序列化前按 `MCP_OUTPUT_LIMIT_BYTES` 闭合整帧 UTF-8 字节，票据共享字段由 `SubmitResult`、`LeaseTicket` 与 `TicketBinding` 单源推导；装不下时为合法长 `request_id` 保留预算并显式置 `ok=False`、`evidence_incomplete=True`，桥层整包拒收超限或非严格 JSON 帧。[运行面架构](../../../../docs/architecture/runtime-surface.md)

全仓有界文本交接统一收口至共享纯原语 [text_budget.py](../../../../contracts/primitives/text_budget.py)，遵循「先在原始全量流上提取确定性结构化事实，再按预算做 UTF-8 码点安全的 `Head + [... elided ...] + Tail` 双端保真裁剪并显式声明缺口」，覆盖验测日志、出站诊断、跨进程错误摘要与 Node 端 [traces.mjs](../../../../bbx-observer/traces.mjs) 长轨迹。宿主 [runtime_hook.py](../../../../assembly/runtime_hook.py) 在 `PostToolUse` 遇到超长截断时以逐级 `dir_fd + O_NOFOLLOW` 安全解包 `<artifact_dir>/.system_generated/steps/<N>/output.txt` 原件，废除 `.get("ok", True)` 缺省放行并在全部拒绝出口回填 `preflight_event_id`。

常驻桥 [bbx_mcp.py](../../../../assembly/bbx_mcp.py) 实施 `CLI_CONTRACT_VERSION` 硬隔离：版本失配立即拒转直至宿主重连刷新 Schema；常规安装态下通过无缓冲 `select.select` 与槽位锁确认无在途调用、无后台线程且无输出背压的帧边界，以 `os.execv` 原地热切至同契约且支持接续的新快照并保留已协商协议状态。四重确定性门禁在事前锁定一致性：[check_handoff_contracts.py](../../../../scripts/checks/check_handoff_contracts.py)、[check_mcp_schemas.py](../../../../scripts/checks/check_mcp_schemas.py)、[test_port_conformance.py](../../../../tests/contracts/test_port_conformance.py) 与 [test_codex_protocol_schema.py](../../../../tests/contracts/test_codex_protocol_schema.py)。

## Alternatives considered

- **在 MCP 桥层事后按字节截断输出或使用宽松 JSON 修补器**：事后截断破坏严格 JSON 并削掉票据身份字段，宽松修补会掩盖生产端序列化缺陷；生产端预留 `request_id` 并显式标 `evidence_incomplete=True` 可防止残缺预览冒充完整凭据。
- **维持各模块 `[:N]` / `[-N:]` 单端静默切片**：取头丢尾端异常汇总，取尾丢首条根因错误，无缺口标记更会误导下游以为日志完整。
- **在 `PostToolUse` 直接信任截断预览或用普通路径打开溢出文件**：预览不含完整 JSON 会漏记合并指针与失败事件，缺少 `dir_fd + O_NOFOLLOW` 则存在符号链接替换风险。
- **跨 `CLI_CONTRACT_VERSION` 允许旧桥猜测转发，或在缓冲 stdin 上触发 `os.execv`**：跨版本转发导致新必填参数缺失或旧标志错位，Python 缓冲预读会在 `os.execv` 时吞掉用户态已读请求帧。
