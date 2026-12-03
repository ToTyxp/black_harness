# ARCHITECTURE — BBX V10 四层多黑盒协同总图

> 第一读者是人；仅描述国家地图级模块职责、单向依赖方向与全局安全红线。

## 1. 全局拓扑与切流数据流

```mermaid
flowchart LR
  Vocab["vocab/<br/>纯值 ID 与 BbxError"] <-- Contracts["contracts/<br/>能力与账本契约 IR"]
  Contracts <-- Boxes["boxes/<br/>互不可见黑盒群"]
  Boxes <-- Assembly["assembly/<br/>唯一总装根与快照构建器"]
  Assembly -->|"publish-release.sh 原子替换"| Current["releases/current<br/>只读快照 (chmod a-w)"]
  Current --> RT["bbx-runtime<br/>无头 CLI + 分槽钩子 + Git 钩子"]
  Current --> CD["bbx-conductor<br/>0 行 Python 规则与审查模板"]
  Current --> OB["bbx-observer<br/>纯只读 sidecar_sdk 面板"]
  Current --> ST["bbx-steward<br/>事后巡检 · 归档 · 架构地图 · 报警无头包"]
```

## 2. 黑盒与总装职责边界表

| 模块路径 | 一句话只管什么 | 明确不管什么 | 上游 -> 下游 |
| :--- | :--- | :--- | :--- |
| `vocab/` | 定义跨多盒共用的强类型标识符（`RunId`、`SliceId`、`CommitOid`、`EventId`、`SessionId`、`BranchRef`）与统一异常 `BbxError` | 严禁执行任何文件/网络 I/O、严禁导入标准库以外模块或堆放单盒私有枚举 | `contracts/ · boxes/ · assembly/ -> 纯值语义标识` |
| `contracts/` | 定义六份接缝契约（`cli_contract.py`、`guard_contract.py`、`worktree_contract.py`、`runner_contract.py`、`ledger_contract.py`、`atlas_contract.py`）与显式回调协议 | 严禁导入任何具体黑盒实现或混入运行态可变全局状态 | `总装层与各独立黑盒 -> 编译期与测试期稳定协议` |
| `boxes/security_guard/` | 唯一安全真理源：维护凭据与敏感路径常量、三态会话认证、槽 2 单调宿主工具裁决、切片绑定回调核验、Codex 新旧双协议 RPC 审批编码与 Git 对象库围栏 | 不直接读取工作树账本实现、不接管代理出站选路 | `宿主钩子 / 热池审批 / Git 操作 -> 单调放行、询问或拦截` |
| `boxes/worktree_occ/` | 管理三级工作树、共享 Git 目录下三级并发锁、内置静态工兵沙箱指令、自包含提交钩子、临时检出副本冻结验测、`.git/bbx/` 原子恢复状态、批次合流、主干快进与一次性 CoW 沙箱 | 不直接导入执行器或安全守卫黑盒、不写全局遥测日志 | `CLI 路由注入回调 -> 隔离切片交付与 verified_sha 快进` |
| `boxes/codex_runner/` | 维护本机回环代理闭锁预检、继承用户原生模型配置并叠加沙箱策略的隔离 `CODEX_HOME`、常驻 UNIX 套接字 `codex app-server` 热池、透明指令与输出 Schema 透传及零副作用池状态查询 | 不保留 `-a never` 降级执行栈、不硬编码私有模型别名、不耦合特定审查提示词 | `TurnRequest -> 结构化 TurnResult 与实时池状态` |
| `boxes/fact_ledger/` | 管理 `0700/0600` 每日追加事件账本 `events/*.jsonl`、尾部残行恢复、`preflight_event_id` 去重、只读会话指针游标及剔除全部路径与原文的脱敏游标投影 | 不介入仓内 OCC 事务锁、不耦合内部邮件发信或常驻守护进程 | `钩子与 CLI 事件 -> 本地私有账本与供事后消费的游标流` |
| `boxes/conductor/` | 纯声明式 Markdown/JSON 编排插件包（`GEMINI.md`、`WORKFLOWS.md`、`REPO_HYGIENE.md`、按需恢复队长、`/bbx-plan-max` 与审查提示词模板） | 严禁包含任何 Python 代码、不维护自动代答钩子状态机或工兵底层协议副本 | `宿主规则加载 -> 调用无头 bbx CLI 与 bbx exec` |
| `boxes/observer_ui/` | 基于 `sidecar_sdk` 的纯只读侧车面板，经 `ro_query.py` 与 `bbx status --pool` 只读展示实时吞吐率、缓存命中率、批次目标与落票进度、异常列表及版本锁定的黑盒架构地图摘要与沙箱交互图 | 严禁暴露任何修改工作区状态或宿主配置的写接口、不扫描宿主私有会话流水 | `侧车轮询 -> 零副作用实时观测视图` |
| `boxes/posthoc_steward/` | 0-day 机械层在默认分支干净树运行 Python/Knip 死代码棘轮并经注入的 `AtlasPort` 推进架构地图水位。LLM 层以统一四态事件机处理减法巡检、会话决策与运行异常（`NEW → IGNORED` 或 `NEW → WRITTEN → CLOSED`），直接写入通过门禁的文档且不自动提交，由 SMTP 发送提醒 | 严禁被 `bbx-runtime` 主流程导入、严禁直接导入 `boxes/arch_atlas/`、不挂载为聊天常驻插件、不后台直接写脏用户主工作树 | `定时或按需 CLI -> 仓外状态、仓内文档与 SMTP 提醒` |
| `boxes/arch_atlas/` | 独立事后黑盒：基于仓内托管的裁剪版 Archify v3.3.4 运行时，从干净树实证提取 Python 展开接口签名、TS/JS 导出路由与拓扑依赖，按模块缓存增量评注，以版本化目录加单文件原子清单产出只读黑盒架构图与增量对比图 | 严禁被 `bbx-runtime` 及其他黑盒导入、不拥有独立调度状态机、不修改目标仓库文件或触发网络更新检查 | `总装注入 AtlasPort -> 仓外版本化只读架构地图与体检摘要` |
| `assembly/` · `scripts/checks/` | 总装根完成运行底座与独立事后工具依赖注入、只读四件套快照构建与 `releases/current` 原子切流回退；静态门禁强制跨盒零互引、零测试后门与唯一安全真源 | 不在总装层堆积业务逻辑，不在生产代码留测试特判分支 | `全仓四层模块 -> chmod a-w 快照与门外双级验收` |

## 3. 乐观派工与只读观测

核心实现模块互不重叠时，编排层省去手工共享契约骨架，用 `run-batch --auto-stage` 并发派工，各切片独立验测落票。单片实现方向分歧较大时，`run --race` 接受 1 至 3 路候选。合流用 `land-batch --handoff` 交出冲突现场，由主控在 `child_wt` 解薄接线冲突，语义冲突用 `bbx run <repo> <run_id> <slice_id> --rebase-target --auto-stage` 交回原热会话修正并复验。

编排层用 `bbx exec --sandbox readonly --multi-agent` 并行探路，用 `bbx exec --sandbox cow --multi-agent` 在隔离副本中审查。架构发现从 `bbx-steward status <repo>` 的 `atlas_audit_path` 读取当前版本体检，缺失时字段为 `null`。观测面板从 `bbx status --pool` 轮询已脱敏的运行池回合标识、步数、耗时、最近工具类别、推理强度、子代理数和吞吐率。

## 4. 全局架构红线

1. **四层单向依赖与跨盒物理不可见**：`boxes/` 内任一黑盒仅准导入标准库、`vocab/`、`contracts/` 及自身盒内子模块，跨盒互引实现、向 `boxes/conductor/` 混入代码或引用旧仓废弃标志均由 `scripts/checks/check_box_boundaries.py` 静态阻断。
2. **五槽单调安全围栏与 Fail-Closed 钩子**：`PreToolUse` 在空输入或损坏载荷下严格返回 `deny`；`untrusted` 会话一律禁止写文件与执行命令；凭据目录与 Codex 敏感配置在任何模式下无条件单调拦截；`merge-main` 合回主干始终触发宿主确认。
3. **三级并发锁与零膨胀提交审计**：共享 Git 目录下严格分离 `contracts/worktree_contract.py` 声明的三把互斥锁（短临界区策略锁 `POLICY_LOCK_FILE`、批次合流锁 `RUN_LOCKS_SUBDIR` 与跨越模型回合的切片独占锁 `SLICE_LOCKS_SUBDIR`）；自包含提交钩子拦截超 `2 MiB` 对象与越界改动。
4. **单指针只读快照与平滑交接**：所有运行态入口统一经 `~/.gemini-codex-runs/releases/current` 指向 `chmod -R a-w` 快照；发布切流须先排空旧池并释放启动锁后再执行快照冒烟，支持一键回退至任意 V10 快照或切前 V9 快照。
