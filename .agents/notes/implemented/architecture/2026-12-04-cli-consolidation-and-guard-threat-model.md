# 统一派工入口与安全守卫威胁模型

Status: implemented

## Decision

`work()` 统一 1vN 派工。单任务与并行切片共用隔离执行、冻结验测、自动落票和交付合流流程，恢复依据是批次和切片的持久状态。`--agy-session` 指定 AGY 会话 ID，工兵零拷贝只读查阅对应的 brain/ 目录。

安全守卫的威胁模型是防止 AI 误操作和偷懒（prevent AI slips and laziness）。`work` 和 `cow` 依靠隔离克隆、`git_fence` 与 RPC 审批，`readonly` 保留内核 `bbx_readonly`。brain/ 只读，`~/.netrc` 等凭据路径拒绝访问。`PreToolUse` 对 `merge-main` 和 `update-spec` 原样输出 `force_ask`，将决定交给用户。

CLI 通过撤去 5 个分散入口并引入 `work`，将公开子命令从 14 个收敛为 10 个。`work` 接管交付工作树准备、批次初始化、并行执行与自动落票，恢复时由 `run --auto-stage` 或 `reverify --auto-stage` 落票。健康探测归入 `status --probe`。

`bbx-mcp` 是由宿主按需启动的无状态 Stdio 桥，独立于执行与调度逻辑，无需额外运维。它从 [CLI 契约](../../../../contracts/cli_contract.py) 派生 8 个工具，核心入口为 `bbx_work`、`bbx_exec`、`bbx_merge_main`、`bbx_status`，恢复入口为 `bbx_run`、`bbx_land_batch`、`bbx_update_spec`、`bbx_reverify`。

## Alternatives considered

- 有状态 L2 热会话拓扑要求协调器管理工兵会话的存活与重连。统一 `work()` 使失败后的恢复可以直接依据持久化切片状态。
- 对隔离克隆中的工兵叠加内核沙盒会引入嵌套约束，也会妨碍正常构建与验测。模型误操作由克隆隔离、Git 围栏和 RPC 审批约束，直接在主仓运行的 `readonly` 仍由内核保护。
- 保留分散的公开入口会要求主控维护准备、执行和落票之间的中间状态，增加遗漏验测或落票的机会。正常交付统一由 `work` 管理，失败时可按切片恢复。
- 常驻 MCP 服务要维护端口、生命周期与运行状态。由宿主启动 Stdio 桥即可复用同一 CLI 契约与执行路径。
