# 单热池实证并发定标、零连坐监督器与活性超时协议

Status: implemented

## Decision

基于 `320` 余场配对对照实验，运行器维持单一 `codex app-server` 热池，在 [model-policy.json](../../../../model-policy.json) 中定标 `pool.max_threads=12`、`pool.max_depth=1`、`pool.max_active_turns=16` 与 `pool.max_active_worker_turns=12`；总槽与工兵槽差额构成非工兵保留槽，防 `review`、`consult` 与 `exec` 在工兵满载时饥饿。[准入控制](../../../../boxes/codex_runner/_admission.py) · [守护进程](../../../../boxes/codex_runner/daemon.py)

排队期仅持轻量不可变预约对象，回合执行超时延后至获槽准入后起算，获槽后先验截止期并快拒 `budget_deadline_expired`（落 `not_started` 退费证明、零 RPC 开销）；多等待者共享后台 `_catalog_refresh_task`，排队取消原子撤队且不扣工兵尝试次数。[目录刷新](../../../../boxes/codex_runner/catalog.py)

全局单 `PoolTurnSupervisor`（池阶段 `OPEN → DRAINING → REAPING`）通过 `<config_dir>/app-hold.lock` 防止守护进程重启后双实例或 PID 复用误杀。单回合超时或取消转后台 `detaching` 执行协议级 `turn/interrupt` 与 `thread/backgroundTerminals/clean` 级联清场，对乱序到达的子代理终态采用二分单射重匹配核销，排队请求跨 `REAPING` 阶段存活，将单工兵卡死导致的兄弟回合连坐误杀从 `7/7` 降至 `0/7`。[监督器](../../../../boxes/codex_runner/_supervisor.py) · [分离收割](../../../../boxes/codex_runner/_detach.py)

超时采用 [model-policy.json](../../../../model-policy.json) 驱动的活性感知机制（`idle_sec`、`overtime_idle_sec` 与分档 `effort_turn_timeouts`），中断前过滤中间消息并将主线程正文抢救至 `<out>.partial` 支持热续接；`runner_authority`（`protocol=2`）仅凭真实 `turn_id` 或 `started_attempt_ids` 回写 `thread_id`，预启动慢退先在内存保留 `StoppedTurn` 证据并校验原池消亡。[回合执行](../../../../boxes/codex_runner/turn.py) · [停止凭据](../../../../boxes/codex_runner/_stops.py)

确定性保护与模型处置划界清晰：[帧流处理](../../../../boxes/codex_runner/_frames.py) 对超过 `16 MiB` 的 JSON-RPC 帧以 `<64 KiB` 常数内存流式提取信封并拒超限审批；`turn.py` 对连续相同非空输出且 `exit_code=0` 的空转命令及末尾短周期流重复确定性触发 `turn_loop_breaker`，仅返结构化原因由上游队长决定改写或中止。

## Alternatives considered

- **拆分为读写分离双 `app-server` 热池**：配对实验显示吞吐增益为 `0%`，却倍增守护进程与目录缓存协调成本；单池保留槽位即可零运维隔离非工兵请求。
- **盲目扩池至 `24` 或 `36` 路，或新增批量 `exec queries[]` 接口**：实测 `24` 路以上触发 `4.4` 倍长尾延迟坍塌，而 `max_threads=12` 的单回合多代理已达 `93.7%` 前缀缓存命中率。
- **入队即起算超时，或单回合超时强杀共享 `app-server` / 按时间差减法杀子进程**：提前计时与建沙箱会误杀排队请求并加剧清理竞态，强杀共享服务或进程差集会跨切片误杀并发健康兄弟回合。
- **维持单一固定墙钟超时或全量内存缓冲大帧**：高档只读探路与审查正常活跃常超 `600s`，固定阈值非误杀即慢断；`16` 路并发下数十兆标准输出整包驻留会拉爆 RSS。
