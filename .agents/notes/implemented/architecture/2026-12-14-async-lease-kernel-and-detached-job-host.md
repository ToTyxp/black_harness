# 异步租约内核、独立作业宿主与失败闭合占位

Status: implemented

## Decision

派工接口单轨切换为 `submit`、`wait`、`abort` 与 `update-spec` 异步票据生命周期，彻底退役单次阻塞式同步派工入口。`submit` 按 `request_id` 幂等预扣，原参返原票、异参拒报 `REQUEST_CONFLICT`；`wait_any` 对普通分支与委派分支统一锁定当前活跃 `instance_id` 单轨隔离（跨重建旧票据直报 `LEASE_NOT_FOUND`），落盘 `ESCALATED` 前在切片锁内二次复核实例身份，历史批次统一经只读 `status` 查询。[工作树契约](../../../../contracts/ports/worktree_contract.py) · [执行与并发控制](../../../../docs/architecture/execution-occ.md)

[独立作业宿主](../../../../assembly/bbx_job_host.py) 以 `1 submit = 1 Camp Host` 三步交接（拉起独立会话进程、登记 `handoff_camp` PID、发 `GO` 信号）脱离 MCP Stdio 桥生命周期运行，逐片记 `host_released`；整营异常退出时将未结租约批量封存为 `UNKNOWN`。`abort` 必须向运行器核对池、线程、回合、租约与代次，仅在取得完整停止或未启动证明后才转 `ABORTED` 释放排他写集 `X`，否则持续以 `UNKNOWN` 占位禁重派。确定性层守住指纹校验、排他互斥、预算预扣与停止凭据，模型层仅负责队长拆片/处置与工兵结构化回执（账本分阶段幂等键见 [有状态生命周期笔记](2026-12-25-stateful-resource-lifecycle-and-rollback-governance.md)）。

## Alternatives considered

- **并行保留旧同步阻塞派工与新异步租约动词**：双轨迫使预算预扣、异常恢复、MCP 超时推导与安全守卫同时维护两套状态分支，单轨切换消除重复路径。
- **在 MCP Stdio 桥进程内用后台线程托管工兵营**：宿主重连、插件热切或客户端 EOF 会连带终止桥进程制造半途孤儿回合；独立 `bbx_job_host.py` 解耦了传输断连与后台执行。
- **在 `abort` 超时或断连时乐观释放 `ScopeLease` 写范围**：断连不能证明池端回合与派生子进程已停止，提前释锁会导致并发互踩；失败闭合 `UNKNOWN` 占位直至凭据齐备才守住排他性。
- **允许 `wait_any` 跨已重置实例捞取旧票据**：分支重建后混入旧实例事件会污染当前交付轮次吸纳裁决，单轨锁定活跃实例保持等待语义确定。
