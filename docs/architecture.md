# ARCHITECTURE — BBX V10 四层多黑盒协同总图

> 第一读者是人；仅描述国家地图级模块职责、单向依赖方向与全局安全红线。

## 1. 全局拓扑、三层 1:1 协同模型与切流数据流

```mermaid
flowchart LR
  Vocab["vocab/<br/>纯值 ID 与 BbxError"] <-- Contracts["contracts/<br/>能力与账本契约 IR"]
  Contracts <-- Boxes["boxes/<br/>互不可见黑盒群"]
  Boxes <-- Assembly["assembly/<br/>唯一总装根与快照构建器"]
  Assembly -->|"publish-release.sh 原子替换"| Current["releases/current<br/>只读快照 (chmod a-w)"]
  Current --> RT["bbx-runtime<br/>无头 CLI + Stdio MCP + 分槽钩子 + Git 钩子"]
  Current --> CD["bbx-conductor<br/>0 行 Python 规则与审查模板"]
  Current --> OB["bbx-observer<br/>纯只读 sidecar_sdk 运行态与账本面板"]
```

执行角色与物理三级工作树一一对应。主控 AGY 持有 `main`，负责规划、验收和主干交付。原地小改进入第二轮返工时交队长，用户可指定主控直改。主控按复杂度选择队长模型，每个 `feat/<slug>` 的 `child_wt` 由一名 `bbx-squad-lead` 负责探路、多波派工、恢复、同步与审查。每个 `wt-<slice_id>` 由一名 Codex 工兵负责实现和聚焦验测。

```mermaid
flowchart TB
  L1["Layer 1 · main 主仓 ↔ 主控 AGY<br/>规划 · 1 轮原地小改/显式直改 · 并发派队长 · 信任收口与 merge-main (force_ask)"]
  L2["Layer 2 · child_wt (每个 feat/&lt;slug&gt;) ↔ 分支队长 bbx-squad-lead<br/>分支锁 + 动态 protect= · 探路 · 多波次 work/恢复 · 薄接线 · git merge main · 收口 CoW 审查"]
  L3["Layer 3 · 切片工作树 wt-&lt;slice_id&gt; ↔ Codex 工兵<br/>隔离实现与聚焦 verify_cmd"]
  L1 -->|"并发派分支锁 + coordinator_cid"| L2
  L2 -->|"bbx work / run（透传 protect）"| L3
  L3 -.->|"落票合流"| L2
  L2 -->|"bbx exec --sandbox cow --multi-agent"| Review["独立 CoW 审查副本<br/>只读主控会话 · 意图对齐与实测"]
  Review -.->|"审查回执 repo_head_sha"| L2
  L2 -.->|"交回 (feat/*, verified_sha == reviewed_sha)"| L1
```

## 2. 黑盒与总装职责边界表

| 模块路径 | 一句话只管什么 | 明确不管什么 | 上游 -> 下游 |
| :--- | :--- | :--- | :--- |
| `vocab/` | 定义跨多盒共用的强类型标识符（`RunId`、`SliceId`、`CommitOid`、`EventId`、`SessionId`、`BranchRef`）、工作树布局纯值常量（`WORKTREE_ROOT_PREFIX`、`CHILD_WORKTREES_DIR`）与统一异常 `BbxError` | 严禁执行任何文件/网络 I/O、严禁导入标准库以外模块或堆放单盒私有枚举 | `contracts/ · boxes/ · assembly/ -> 纯值语义标识` |
| `contracts/` | 定义五份接缝契约（`cli_contract.py`、`guard_contract.py`、`worktree_contract.py`、`runner_contract.py`、`ledger_contract.py`）与显式回调协议 | 严禁导入任何具体黑盒实现或混入运行态可变全局状态 | `总装层与各独立黑盒 -> 编译期与测试期稳定协议` |
| `boxes/security_guard/` | 唯一安全真理源：维护凭据与敏感路径常量、三态会话认证、槽 2 单调宿主工具裁决、分支锁与动态 `protect=` 双向校验、全源 `verify_cmd` 静态检查、Codex 新旧双协议 RPC 审批编码与 Git 对象库围栏 | 不直接读取工作树账本实现、不接管代理出站选路 | `宿主钩子 / 热池审批 / Git 操作 -> 单调放行、询问或拦截` |
| `boxes/worktree_occ/` | 管理三级工作树、共享 Git 目录下三级并发锁、内置静态工兵沙箱指令、自包含提交钩子、临时检出副本冻结验测、`.git/bbx/` 原子恢复状态、批次合流、主干快进与一次性 CoW 沙箱 | 不直接导入执行器或安全守卫黑盒、不写全局遥测日志 | `CLI 路由注入回调 -> 隔离切片交付与 verified_sha 快进` |
| `boxes/codex_runner/` | 维护本机回环代理闭锁预检、继承用户原生模型配置并叠加沙箱策略的隔离 `CODEX_HOME`、常驻 UNIX 套接字 `codex app-server` 热池、透明指令与输出 Schema 透传及零副作用池状态查询 | 不保留 `-a never` 降级执行栈、不硬编码私有模型别名、不耦合特定审查提示词 | `TurnRequest -> 结构化 TurnResult 与实时池状态` |
| `boxes/fact_ledger/` | 管理 `0700/0600` 每日追加事件账本 `events/*.jsonl`、尾部残行恢复、`preflight_event_id` 去重、只读会话指针游标及剔除全部路径与原文的脱敏游标投影 | 不介入仓内 OCC 事务锁、不耦合内部邮件发信或常驻守护进程 | `钩子与 CLI 事件 -> 本地私有账本与供事后消费的游标流` |
| `boxes/conductor/` | 纯声明式 Markdown/JSON 编排插件包（`GEMINI.md`、`WORKFLOWS.md`、`REPO_HYGIENE.md`、1 分支 1 队长 `bbx-squad-lead`、`/bbx-plan-max` 与意图对齐审查提示词模板） | 严禁包含任何 Python 代码、不维护自动代答钩子状态机或工兵底层协议副本 | `宿主规则加载 -> 调用 bbx MCP 工具或 CLI` |
| `boxes/observer_ui/` | 基于 `sidecar_sdk` 的纯只读侧车面板，经 `ro_query.py` 与 `bbx status --pool` 只读展示实时吞吐率、缓存命中率、活跃工兵、批次进度、合流记录与近期事件 | 严禁暴露任何修改工作区状态或宿主配置的写接口、不承载架构图渲染或事后治理逻辑、不扫描宿主私有会话流水 | `侧车轮询 -> 零副作用实时观测视图` |
| `assembly/` · `scripts/checks/` | 总装根完成运行底座依赖注入、只读三件套快照构建与 `releases/current` 原子切流回退；静态门禁强制跨盒零互引、禁引已退役事后模块、零测试后门与唯一安全真源 | 不在总装层堆积业务逻辑，不在生产代码留测试特判分支 | `全仓四层模块 -> chmod a-w 快照与门外双级验收` |

## 3. 运行时入口、乐观派工与只读观测

`bbx-runtime` 提供 10 个无头 CLI 子命令。宿主按需启动无状态 Stdio MCP 桥 [bbx-mcp](../assembly/bbx_mcp.py)，从 [CLI 契约](../contracts/cli_contract.py) 派生 4 个核心工具（`bbx_work`、`bbx_exec`、`bbx_merge_main`、`bbx_status`）和 4 个恢复工具（`bbx_run`、`bbx_land_batch`、`bbx_update_spec`、`bbx_reverify`）。

`bbx work` 统一 1vN 派工。单任务用 `--intent` 和 `--verify-cmd`，可用 `--race` 运行 1 至 3 路候选。并行任务用 `--slices` 或 `--slices-file` 声明写入范围互不重叠的切片。切片独立执行、验测并自动落票，全部通过后合流到交付分支。`--agy-session` 按 AGY 会话 ID 提供原始 brain/ 目录的零拷贝只读访问。

合流冲突用 `bbx land-batch --handoff` 交队长在已登记的 `child_wt` 修薄接线。语义冲突用 `bbx run <repo> <run_id> <slice_id> --rebase-target --auto-stage` 交原切片修正并复验。各并行分支交卷后，队长用 `git merge main` 同步分叉分支，保留 `landed_oid` 祖先链与 `gc` 回收依据。

编排层用 `bbx exec --sandbox readonly --multi-agent` 并行探路，收口审查用 `cow` 隔离副本。运行时健康探测使用 `bbx status --probe`。观测面板从 `bbx status --pool` 轮询脱敏的回合标识、步数、耗时、最近工具类别、推理强度、子代理数和吞吐率，经 `ro_query.py` 无锁只读展示批次、合流与事件。仓外工具无锁只读消费追加事实账本与 Git 元数据，用于离线治理和架构制图。

## 4. 全局架构红线

1. **四层单向依赖与跨盒物理不可见**：`boxes/` 内任一黑盒仅准导入标准库、`vocab/`、`contracts/` 及自身盒内子模块，跨盒互引实现、向 `boxes/conductor/` 混入代码或引用旧仓废弃标志均由 `scripts/checks/check_box_boundaries.py` 静态阻断。
2. **安全守卫防止 AI 误操作和偷懒（prevent AI slips and laziness）**。`work` 派工与 `cow` 审查依靠隔离克隆、`git_fence` 和 RPC 审批约束写入与 Git 操作。`readonly` 保留内核 `bbx_readonly`，拒绝访问 `~/.netrc` 等凭据，工兵与受限子代理对 brain/ 只读（主控保留自身工件读写权限）。`.bbx-worktrees-*` 下除 `children` 子目录（`child_wt`）外的切片工作树对主控只读，写删操作、切片内非只读命令与指向切片的 `--out` 均返回 `deny`。`PreToolUse` 对空输入或损坏载荷返回 `deny`。主控的 `update-spec` 返回宿主 `ask`，由宿主按用户审批设置裁决。`merge-main`（CLI 与 MCP），以及主控执行 `git merge`（已检出 `feat/*` 分支且无切分支或 `GIT_*` 环境覆盖的纯 `--ff-only` 单引用快进除外）、`git rebase`、`git reset` 等原生合并或破坏性 Git 命令、`git push`、`gc --apply` 或发布脚本时，钩子均返回带命中项说明的 `force_ask`，须由用户逐次确认。嵌套 Shell 最多检查三层，遇到第四层时对主控返回 `force_ask`，对工兵返回 `deny`。可写隔离克隆内的工兵可自行重置提交或还原文件，工兵执行 `git push` 仍返回 `deny`。`untrusted` 会话禁止写文件与执行命令，凭据与 Codex 敏感配置受单调拦截。
3. **三级并发锁与零膨胀提交审计**：共享 Git 目录下严格分离 `contracts/worktree_contract.py` 声明的三把互斥锁（短临界区策略锁 `POLICY_LOCK_FILE`、批次合流锁 `RUN_LOCKS_SUBDIR` 与跨越模型回合的切片独占锁 `SLICE_LOCKS_SUBDIR`）；自包含提交钩子拦截超 `2 MiB` 对象与越界改动。
4. **单指针只读快照与平滑交接**：所有运行态入口统一经 `~/.gemini-codex-runs/releases/current` 指向 `chmod -R a-w` 快照；发布切流须先排空旧池并释放启动锁后再执行快照冒烟，支持一键回退至任意 V10 快照。
5. **三层分支交付与双重保护**。主控负责 `main` 和主干快进交付，每个 `feat/<slug>` 由一名分支队长负责，Codex 工兵在独立切片工作树实现与验测。队长由 `[SUBAGENT_LOCK role=squad_lead branch=feat/<slug> repo=<repo_real> protect=<csv>]` 绑定到仓库及分支，恢复操作还须匹配当前分支实例。主控按任务选择 `protect=` glob，守卫同时拦截队长在已登记 `child_wt` 内对保护路径的写入，并校验派工与恢复保留各片有效 `scope.protected`。队长只读访问主仓，写入限于绑定工作树和受控审查输出位置。
6. **同源静态验测与受审提交交付**。总装将解析后的所有有效 `verify_cmd`（含批次默认值及 `--slices-file` 内嵌命令）交由安全守卫统一静态校验。`_verify.py` 与 CoW 使用隔离副本，均不嵌套 OS 级 Seatbelt 写沙箱。队长在分支收口时对照主控会话集中实证审查，使用 CoW 回执的 `repo_head_sha` 确认 `reviewed_sha == verified_sha`。全部并行分支交卷后，主控顺次合入。分叉分支由队长在 `child_wt` 执行 `git merge main`，对合并 HEAD 重取验测和审查证据，遇上游触及保护项时交回主控。
