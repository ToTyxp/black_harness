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

执行角色与物理三级工作树一一对应。主控 AGY 持有 `main`，负责规划、验收和主干交付。原地小改进入第二轮返工时交队长，用户可指定主控直改。主控先用 `bbx branch` 登记 `child_wt` 和分支契约，再用一行分支锁唤起队长。每个 `feat/<slug>` 由一名 `bbx-squad-lead` 负责探路、多波派工、恢复、同步与审查。每个 `wt-<slice_id>` 由一名 Codex 工兵负责实现和聚焦验测。

```mermaid
flowchart TB
  L1["Layer 1 · main 主仓 ↔ 主控 AGY<br/>规划 · 1 轮原地小改/显式直改 · 并发派队长 · 信任收口与 merge-main (force_ask)"]
  L2["Layer 2 · child_wt (每个 feat/&lt;slug&gt;) ↔ 分支队长 bbx-squad-lead<br/>探路 · 多波派工与恢复 · 整合 · git merge main · 收口审查"]
  L3["Layer 3 · 切片工作树 wt-&lt;slice_id&gt; ↔ Codex 工兵<br/>隔离实现与聚焦 verify_cmd"]
  L1 -->|"bbx branch → 分支锁"| L2
  L2 -->|"bbx work（继承分支契约与待修报告）"| L3
  L3 -.->|"落票合流"| L2
  L2 -->|"bbx review（定格 main 与 HEAD）"| Review["独立 CoW 审查副本<br/>先实跑门禁 · 按需做意图与代码审查"]
  Review -.->|"审查回执 repo_head_sha"| L2
  L2 -.->|"交回 (feat/*, verified_sha == reviewed_sha)"| L1
```

## 2. 黑盒与总装职责边界表

| 模块路径 | 一句话只管什么 | 明确不管什么 | 上游 -> 下游 |
| :--- | :--- | :--- | :--- |
| `vocab/` | 定义跨多盒共用的强类型标识符（`RunId`、`SliceId`、`CommitOid`、`EventId`、`SessionId`、`BranchRef`）、工作树布局纯值常量（`WORKTREE_ROOT_PREFIX`、`CHILD_WORKTREES_DIR`）与统一异常 `BbxError` | 严禁执行任何文件/网络 I/O、严禁导入标准库以外模块或堆放单盒私有枚举 | `contracts/ · boxes/ · assembly/ -> 纯值语义标识` |
| `contracts/` | 定义五份接缝契约（`cli_contract.py`、`guard_contract.py`、`worktree_contract.py`、`runner_contract.py`、`ledger_contract.py`）与显式回调协议 | 严禁导入任何具体黑盒实现或混入运行态可变全局状态 | `总装层与各独立黑盒 -> 编译期与测试期稳定协议` |
| `boxes/security_guard/` | 唯一安全真源：凭据红线、三态会话认证、槽 2 宿主工具裁决、分支锁与快照保护并集、`gate` 与 `verify_cmd` 静态检查、RPC 审批与 Git 对象库围栏 | 不直接读取工作树账本实现、不接管代理出站选路 | `宿主钩子 / 热池审批 / Git 操作 -> 单调放行、询问或拦截` |
| `boxes/worktree_occ/` | 管理三级工作树与并发锁、分支快照与审查归档、工兵指令与提交钩子、冻结验测、批次合流、主干快进与 CoW 副本 | 不直接导入执行器或安全守卫黑盒、不写全局遥测日志 | `CLI 路由注入回调 -> 隔离切片交付与 verified_sha 快进` |
| `boxes/codex_runner/` | 维护本机回环代理闭锁预检、继承用户原生模型配置并叠加沙箱策略的隔离 `CODEX_HOME`、常驻 UNIX 套接字 `codex app-server` 热池、透明指令与输出 Schema 透传及零副作用池状态查询 | 不保留 `-a never` 降级执行栈、不硬编码私有模型别名、不耦合特定审查提示词 | `TurnRequest -> 结构化 TurnResult 与实时池状态` |
| `boxes/fact_ledger/` | 管理 `0700/0600` 每日追加事件账本 `events/*.jsonl`、尾部残行恢复、`preflight_event_id` 去重、只读会话指针游标及剔除全部路径与原文的脱敏游标投影 | 不介入仓内 OCC 事务锁、不耦合内部邮件发信或常驻守护进程 | `钩子与 CLI 事件 -> 本地私有账本与供事后消费的游标流` |
| `boxes/conductor/` | 纯声明式 Markdown/JSON 编排插件包（`GEMINI.md`、`WORKFLOWS.md`、`REPO_HYGIENE.md`、1 分支 1 队长 `bbx-squad-lead`、`/bbx-plan-max` 与意图对齐审查提示词模板） | 严禁包含任何 Python 代码、不维护自动代答钩子状态机或工兵底层协议副本 | `宿主规则加载 -> 调用 bbx MCP 工具或 CLI` |
| `boxes/observer_ui/` | 基于 `sidecar_sdk` 的纯只读侧车面板，经 `ro_query.py` 与 `bbx status --pool` 只读展示实时吞吐率、缓存命中率、活跃工兵、批次进度、合流记录与近期事件 | 严禁暴露任何修改工作区状态或宿主配置的写接口、不承载架构图渲染或事后治理逻辑、不扫描宿主私有会话流水 | `侧车轮询 -> 零副作用实时观测视图` |
| `assembly/` · `scripts/checks/` | 总装根完成运行底座依赖注入、只读三件套快照构建与 `releases/current` 原子切流回退；静态门禁强制跨盒零互引、禁引已退役事后模块、零测试后门与唯一安全真源 | 不在总装层堆积业务逻辑，不在生产代码留测试特判分支 | `全仓四层模块 -> chmod a-w 快照与门外双级验收` |

## 3. 运行时入口、乐观派工与只读观测

`bbx-runtime` 的 [CLI 契约](../contracts/cli_contract.py) 10.3 定义 12 个子命令。[无状态 Stdio MCP 桥](../assembly/bbx_mcp.py) 据此派生 10 个工具。`recast` 与 `gc` 仅经 CLI 暴露。

交付按 `branch → work → review → merge-main` 推进。`bbx branch` 在共享 Git 目录 `.git/bbx/instances/` 冻结 `instance_id`、`contract_version`、`protect`、`plan` 或 `goal`、`gate` 与可选会话目录。契约变化递增版本，实例重建轮换 ID。单片派工常用 `repo`、`branch`、`verify_cmd` 三键。并行切片可在写入范围内独立修改共享枢纽。工兵继承计划和同实例同版本的最新阻断报告路径。独立调用可显式传参。宿主在干净临时检出中验测通过后落票。

OCC 在批次锁内、策略锁外用 `merge-tree` 重放切片，在干净候选检出中去重执行共享路径的 `verify_cmd`。验测失败阻断完整合流，`handoff` 逐片验测、报告冲突并合入兼容的已落票切片。`work` 同 `run_id` 重试先恢复 `pending_landing`、免模型补落 `pending_stage`，再携诊断续接无围栏硬错误的未落票会话。`124` 超时仅在围栏通过、会话已绑定且保全了提交或脏路径时自动续跑一次。

队长在已登记的 `child_wt` 按 `handoff` 回执整合，切片语义冲突可用 `bbx run <repo> <run_id> <slice_id> --rebase-target --auto-stage` 交原切片修正并复验。

`bbx review` 确认 `child_wt` 干净，锁定 `HEAD` 与主干，取三点差异并在 CoW Git 检出中先跑 `gate`。失败返回 `REVIEW_GATE_FAILED`，跳过模型和归档，不扣修复轮次。通过后，若同版本上轮 `PASS` 且意图对齐、主干快进且变更文件零交集、HEAD 未变或仅干净同步主干、无 `focus`，直接签发刷新报告。其余通过门禁的审查由模型使用同快照模板、Schema 和 `gate_verified`，免重跑门禁。OCC 按实例校验并在树外只读归档报告。仅主干漂移时修复轮次维持原值。同步合并保留 `landed_oid` 祖先链供 `gc` 回收，合入按实例封存或清理快照。

`bbx exec` 用 `readonly` 探路与核验计划，用 `cow` 对已提交快照隔离排障，以 `repo_head_sha` 核对受验提交。工兵与审查器加载工作树根 `AGENTS.md`。`bbx status` 列出活跃分支契约，并按契约版本、受审 HEAD 与主干基准计算审查新鲜度。观测面板通过 `bbx status --pool` 和 `ro_query.py` 只读展示脱敏指标与账本。仓外工具无锁只读消费追加事实账本与 Git 元数据。

## 4. 全局架构红线

1. **四层单向依赖与跨盒物理不可见**：`boxes/` 内任一黑盒仅准导入标准库、`vocab/`、`contracts/` 及自身盒内子模块，跨盒互引实现、向 `boxes/conductor/` 混入代码或引用旧仓废弃标志均由 `scripts/checks/check_box_boundaries.py` 静态阻断。
2. **安全守卫防止 AI 误操作和偷懒（prevent AI slips and laziness）**。`work` 派工与 `cow` 审查依靠隔离克隆、`git_fence` 和 RPC 审批约束写入与 Git 操作。`readonly` 保留内核 `bbx_readonly`，拒绝访问 `~/.netrc` 等凭据，工兵与受限子代理对 brain/ 只读（主控保留自身工件读写权限）。`.bbx-worktrees-*` 下除 `children` 子目录（`child_wt`）外的切片工作树对主控只读，写删操作、切片内非只读命令与指向切片的 `--out` 均返回 `deny`。`PreToolUse` 对空输入或损坏载荷返回 `deny`。主控的 `update-spec` 返回宿主 `ask`，由宿主按用户审批设置裁决。`merge-main`（CLI 与 MCP），以及主控执行 `git merge`（已检出 `feat/*` 分支且无切分支或 `GIT_*` 环境覆盖的纯 `--ff-only` 单引用快进除外）、`git rebase`、`git reset` 等原生合并或破坏性 Git 命令、`git push`、`gc --apply` 或发布脚本时，钩子均返回带命中项说明的 `force_ask`，须由用户逐次确认。嵌套 Shell 最多检查三层，遇到第四层时对主控返回 `force_ask`，对工兵返回 `deny`。可写隔离克隆内的工兵可自行重置提交或还原文件，工兵执行 `git push` 仍返回 `deny`。`untrusted` 会话禁止写文件与执行命令，凭据与 Codex 敏感配置受单调拦截。
3. **三级并发锁与零膨胀提交审计**。共享 Git 目录下的锁按切片锁 → 批次锁 → 策略锁顺序嵌套，策略锁只护短临界区。自包含提交钩子拦截超 `2 MiB` 对象与越界改动。
4. **单指针只读快照与平滑交接**：所有运行态入口统一经 `~/.gemini-codex-runs/releases/current` 指向 `chmod -R a-w` 快照；发布切流须先排空旧池并释放启动锁后再执行快照冒烟，支持一键回退至任意 V10 快照。
5. **绑定分支实例与保护并集**。分支锁绑定队长的仓库、分支和保护范围，守卫对派工、恢复及 `child_wt` 写入执行锁内保护与当前快照保护的并集。恢复须匹配分支实例，合流复核切片规约与当前快照保护。分支审查输出位于工作树外。
6. **同源静态验测与受审提交交付**。守卫静态校验 `verify_cmd` 与 `gate`。冻结验测和 CoW 审查均在隔离副本中进行。队长凭 `repo_head_sha` 确认 `reviewed_sha == verified_sha`。分支交卷后主控顺次合入。分叉时队长在 `child_wt` 执行 `git merge main` 后重送审，上游触及保护项时交回主控。
