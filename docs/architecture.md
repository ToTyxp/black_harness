# ARCHITECTURE — BBX V10 四层多黑盒协同总图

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

AGY 或 Codex 主控持有 `main`，先登记 `child_wt` 和分支契约，再用分支锁唤起队长。每个交付分支由一名队长负责，每个切片由一名 Codex 工兵实现和验测。

```mermaid
flowchart TB
  L1["Layer 1 · main 主仓 ↔ 主控 AGY / Codex<br/>规划 · 1 轮原地小改/显式直改 · 并发派队长 · 验收与 merge-main 人工确认"]
  L2["Layer 2 · child_wt (每个 feat/&lt;slug&gt;) ↔ 分支队长 bbx-squad-lead<br/>探路 · 多波派工与恢复 · 整合 · git merge &lt;base&gt; · 收口审查"]
  L3["Layer 3 · jj 工作区 wt-&lt;slice_id&gt; ↔ Codex 工兵<br/>编辑文件与聚焦检查"]
  L1 -->|"bbx branch → 分支锁"| L2
  L2 -->|"bbx work（继承分支契约与待修报告）"| L3
  L3 -.->|"deliverables → 运行时导出候选提交、验测、落票合流"| L2
  L2 -->|"bbx review（定格 base_ref 与 HEAD）"| Review["独立 CoW 审查副本<br/>先实跑门禁 · 按需做意图与代码审查"]
  Review -.->|"审查回执 repo_head_sha"| L2
  L2 -.->|"交回 (feat/*, verified_sha == reviewed_sha)"| L1
```

## 2. 黑盒与总装职责边界表

| 模块路径 | 一句话只管什么 | 明确不管什么 | 上游 -> 下游 |
| :--- | :--- | :--- | :--- |
| `vocab/` | 强类型 ID、工作树布局常量与 `BbxError` | 仅用标准库，禁 I/O 和单盒私有枚举 | 契约与总装共享纯值 |
| `contracts/` | 定义能力、账本与回调协议 | 禁导入黑盒或持有可变全局状态 | 总装与各盒共享契约 |
| `boxes/security_guard/` | 唯一安全真源：凭据红线、三态会话认证、槽 2 宿主工具裁决、分支锁与快照保护并集、`gate` 与 `verify_cmd` 静态检查、RPC 审批与 Git 对象库围栏 | 不直接读取工作树账本实现、不接管代理出站选路 | `宿主钩子 / 热池审批 / Git 操作 -> 单调放行、询问或拦截` |
| `boxes/worktree_occ/` | 管理三级工作树与并发锁、分支快照与审查归档、jj 工作区、工兵指令、候选提交导出与审计、冻结验测、批次合流、主干快进与 CoW 副本 | 不直接导入执行器或安全守卫黑盒、不写全局遥测日志 | `CLI 路由注入回调 -> 隔离切片交付与 verified_sha 快进` |
| `boxes/agy_relay/` | 经 AGY CLI 绑定分支与通信会话，校验唤起或续接事件，记录回传用量 | 不代队长派工或裁决验收 | `LeadPort -> LeadReply` |
| `boxes/codex_runner/` | 回环代理闭锁预检、继承用户模型配置并叠加沙箱策略的隔离 `CODEX_HOME`、常驻 UNIX 套接字 `codex app-server` 热池、指令与 Schema 透传、只读查池 | 不保留 `-a never` 降级执行栈、不硬编码私有模型别名、不耦合特定审查提示词 | `TurnRequest -> 结构化 TurnResult 与实时池状态` |
| `boxes/fact_ledger/` | 管理 `0700/0600` 每日追加事件账本 `events/*.jsonl`、尾部残行恢复、`preflight_event_id` 去重、本地会话指针与脱敏统计摘要 | 不介入仓内 OCC 事务锁、不耦合内部邮件发信或常驻守护进程 | `钩子与 CLI 事件 -> 本地私有账本供仓外工具无锁直读` |
| `boxes/conductor/` | 主控规则、队长规程、计划核验、审查模板 | 纯声明包，禁止 Python 和自动代答 | 宿主调用 MCP 或 CLI |
| `boxes/observer_ui/` | 通过 `sidecar_sdk` 只读展示吞吐、活跃工兵、合流与事件 | 禁写接口、架构图谱和私有会话扫描 | 只读账本与 `bbx status --pool` |
| `assembly/` · `scripts/checks/` | 依赖注入、只读快照、原子切流、静态围栏 | 禁业务逻辑与测试特判 | 四层主干 → 只读三件套 |

## 3. 运行时入口、乐观派工与只读观测

`bbx-runtime` 的 [CLI 契约](../contracts/cli_contract.py) 10.6 定义 14 个子命令。[无状态 Stdio MCP 桥](../assembly/bbx_mcp.py) 据此派生 11 个工具。`lead`、`recast` 与 `gc` 仅经 CLI 暴露。

Codex 在已启用项目的根会话加载 [主控规程](../boxes/conductor/prompts/CODEX.md)。主控选择分工与档位，`lead` 从实例生成分支锁，AGY 通信会话调用原生队长。模型回传摘要，OCC 核对新审查、目标、基准与干净 HEAD。Codex 树干经 CLI 和 MCP 共用的原生弹窗逐次确认。OCC 等待时释放锁，重新加锁后复核证据再快进。AGY 仍使用宿主 `force_ask`。

Plan 树干 `feat/<plan>` 从 `main` 迁出。单线直接在树干派工。并行子分支 `feat/<plan>--<sub>` 用 `--base` 绑定树干，受审后由主控用 `merge-branch` 合回冻结父分支，无需确认。只有树干可用 `merge-main` 合回 `main` 并触发确认。

`bbx branch` 在共享 Git 目录 `.git/bbx/instances/` 冻结 `instance_id`、`contract_version`、`base_ref`、`protect`、`plan` 或 `goal`、`gate` 与可选会话目录。契约变化递增版本，实例重建轮换 ID。单片派工常用 `repo`、`branch`、`verify_cmd` 三键。并行切片可在写入范围内独立修改共享枢纽。工兵继承计划和同实例同版本的最新阻断报告路径。独立调用可显式传参。

切片硬依赖 `jj >= 0.48`，预检失败报 `JJ_VERSION_UNSUPPORTED`。OCC 在主仓外按分支实例创建 Git 与 jj 共址的隔离仓，每次建区先同步冻结基线，再用 `jj workspace add` 按批次、切片和代次创建独立工作区。

工兵回执中的结构化清单由 `TurnResult.deliverables` 传递，列全相对 `base_sha` 的改动。`completed` 清单非空，`blocked` 空清单不产生新候选。运行时用临时索引仅纳入清单改动，以 `git commit-tree -p <base_sha>` 导出单个 Git 候选提交。验测、落票与恢复以持久化的候选 OID 为准。

OCC 在批次锁内、策略锁外用 `merge-tree` 重放切片，在干净候选检出中去重执行共享路径的 `verify_cmd`。验测失败阻断完整合流，`handoff` 逐片验测、报告冲突并合入兼容的已落票切片。`work` 同 `run_id` 重试先恢复 `pending_landing`、免模型补落 `pending_stage`，再携诊断续接无围栏硬错误的未落票会话。`124` 超时仅在围栏通过、会话已绑定且草稿有新进展时自动续跑一次。

队长在已登记的 `child_wt` 按 `handoff` 回执整合，切片语义冲突可用 `bbx run <repo> <run_id> <slice_id> --rebase-target --auto-stage` 交原切片修正并复验。

`bbx review` 确认 `child_wt` 干净，锁定 `HEAD` 与冻结的 `base_ref`，取三点差异并在 CoW Git 检出中先跑 `gate`。失败返回 `REVIEW_GATE_FAILED`，跳过模型和归档，不扣修复轮次。上轮审查同版本且意图对齐的 `PASS`，遇基准快进、零交集干净同步且无 `focus` 时可直接刷新报告。纯汇总树干的已审合流链覆盖整支差异、冻结总门禁通过且无额外审查要求时，也跳过模型。其余通过门禁的审查由模型使用同快照模板、Schema 和 `gate_verified`，免重跑门禁。OCC 按实例校验并在树外只读归档报告。仅基准漂移时修复轮次维持原值。队长每次至多修复复审 2 轮，主控可按收敛证据在原边界内续批，单分支累计至多 8 轮。同步合并保留 `landed_oid` 祖先链供 `gc` 回收，合入按实例封存或清理快照。

`bbx exec` 用 `readonly` 探路与核验计划，用 `cow` 对已提交快照隔离排障，以 `repo_head_sha` 核对受验提交。工兵与审查器加载工作树根 `AGENTS.md`。`bbx status` 列出活跃分支契约，并按契约版本、受审 HEAD 与分支基准计算审查新鲜度。观测面板只读展示脱敏指标与账本。仓外工具无锁读取事实账本与 Git 元数据。

## 4. 全局架构红线

1. **四层单向依赖**：`boxes/` 各盒仅可导入标准库、`vocab/`、`contracts/` 与自身模块。`check_box_boundaries.py` 禁跨盒导入、编排包混入代码及引用废弃标志。
2. **安全守卫防止 AI 误操作和偷懒（prevent AI slips and laziness）**。`work` 派工与 `cow` 审查分别使用 jj 工作区与 Git CoW 副本，由 `git_fence` 和 RPC 审批约束写入与 Git 操作。`readonly` 保留内核 `bbx_readonly`，拒绝访问 `~/.netrc` 等凭据，工兵与受限子代理对 brain/ 只读（主控保留自身工件读写权限）。`.bbx-worktrees-*` 下除 `children` 子目录（`child_wt`）外的切片工作树对主控只读，写删操作、切片内非只读命令与指向切片的 `--out` 均返回 `deny`。`PreToolUse` 对空输入或损坏载荷返回 `deny`。主控的 `update-spec` 返回宿主 `ask`，由宿主按用户审批设置裁决。`merge-main`（CLI 与 MCP），以及主控执行 `git merge`（已检出 `feat/*` 且通过守卫检查的非交互合并除外）、`git rebase`、`git reset` 等原生合并或破坏性 Git 命令、`git push`、`gc --apply` 或发布脚本时，钩子均返回带命中项说明的 `force_ask`，嵌套 Shell 超过三层时主控需确认，工兵被拒绝。禁止工兵推送。`untrusted` 会话禁止写文件与执行命令，凭据与 Codex 敏感配置受单调拦截。
3. **三级并发锁与候选审计**。共享 Git 目录下的锁按切片锁 → 批次锁 → 策略锁顺序嵌套，策略锁只护短临界区。OCC 独立校验工作区绑定与候选 OID，审计提交身份、符号链接、写入范围和保护路径（含重命名两端），拒绝超过 `2 MiB` 的 blob。
4. **单指针只读快照与平滑交接**：所有运行态入口统一经 `~/.gemini-codex-runs/releases/current` 指向 `chmod -R a-w` 快照；发布切流须先排空旧池并释放启动锁后再执行快照冒烟，支持一键回退至任意 V10 快照。
5. **绑定分支实例与保护并集**。分支锁绑定队长的仓库、分支和保护范围，守卫对派工、恢复及 `child_wt` 写入执行锁内保护与当前快照保护的并集。恢复须匹配分支实例，合流复核切片规约与当前快照保护。分支审查输出位于工作树外。
6. **同源静态验测与受审提交交付**。守卫静态校验 `verify_cmd` 与 `gate`。宿主在干净临时检出中验测候选，通过后落票。队长凭 `repo_head_sha` 确认 `reviewed_sha == verified_sha`。分支交卷后主控顺次合入。分叉时队长在 `child_wt` 执行 `git merge --no-edit <base>` 后重送审，`<base>` 取快照基准短名，上游触及保护项时交回主控。
