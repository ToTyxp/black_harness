# 首个稳定版的迁移依赖图与验收矩阵

源版本 `34b70c13aa33e8052f001f2d97695b91aea87f88`，Go 起点 `0fa0990cca0d7ff3bac436a3868269501a2b96bc`。目标是在独立的 Go 仓以相同的公开入口和持久状态运行 BBX。批准的范围见[迁移边界](migration.md)，工程与性能门禁见[验收规程](acceptance.md)。本表列交付责任，验收成绩只认同树的实跑记录。

## 依赖与交付

```mermaid
flowchart TD
  F[源码准入与样本登记] --> V[语汇与原语]
  V --> P[策略]
  P --> S[分支快照]
  V --> S
  S --> G[守卫端口]
  G --> R[运行器端口]
  R --> W[工作树端口]
  S --> L[队长与审查端口]
  V --> D[账本端口]
  W --> C[命令语法与回执]
  L --> C
  C --> M[MCP 工具映射]
  G --> GB[守卫]
  W --> GB
  C --> GB
  L --> GB
  R --> RB[运行器与热池]
  W --> OB[工作树与租约]
  L --> LB[中继和审查]
  D --> DB[账本]
  GB --> A[总装]
  RB --> A
  OB --> A
  LB --> A
  DB --> A
  M --> A
  A --> T[隔离候选验收]
  T --> X[实模及原版 Observer 验收]
  X --> B[清理后重新验收同一树]
```

图中边表示交付需要，调用方向以[架构契约](architecture.md)为准。下游拿到冻结的 Go 签名和样本后，可用固定替身独立开发。盒之间只通过合同交接，总装负责唯一绑定。端口中 Python 的类型检查期引用在 Go 会形成环，分支实例和审查快照单独归属 `contracts/ports/worktree/snapshot`，由工作树端口公开原名。CLI、MCP、宿主钩子、作业宿主和热池可执行包由 `assembly` 统一管理。

每个单元在仓内独立检出，独立索引、缓存与临时目录。通过冻结补丁交接。每笔实现包含必要测试，先逐包实测，独立评审和主仓验证后再排入后继。下表的角色名对应本次工作区，表内大单元仍按可独立验证的职责拆提交。主负责公共入口、合流证据、外部依赖协调和最终工程验收。

| 单元及修改范围 | 负责人 | 前置和公开入口 | 验收与独立评审 |
|---|---|---|---|
| 工程围栏 internal/check、cmd/bbx-check | catalog、review_fence、unit、主 | 步骤 0 和原 16 项检查 | 拒绝无归属、伪样本、非法依赖与缺失证据。review_fence、coverage、system、主交叉评审 |
| 语汇 vocab | coverage | ID、引用、协议和领域错误 | 语法、错误码、诊断与保留字段。review_fence |
| 文本和源码指标 primitives/textbudget、sourcemetrics | report | UTF-8 预算，路径、Python 静态识别 | 断字、截断证据、复杂度、基线增量。coverage、source |
| Unicode 与路径 primitives/pathrules | source、candidate | 原版字符数据、保护规则和冲突见证 | 组合字符、大小写、目录边界、范围交集。candidate、affected、integration |
| JSON 和 Schema primitives/jsonstrict、schema | unit | vocab，严格解码和键集合 | 重复键、非有限数、非法编码与序列化。inventory、system |
| 环境与原子读写 primitives/runtimeenv、atomicio | inventory | vocab、jsonstrict | 环境最小化、真实锁、替换失败保全。source、deps |
| 编辑与 Python 源码检查 primitives/batchedits、pysource | affected、catalog | 路径原语、原版编译判例 | 行号、改名、批量失败原子性、语法和符号。inventory、source |
| 三份策略 contracts/policies | deps | schema、jsonstrict、pathrules | 原配置逐字节来源、角色档位、守卫与审查正反例。source、unit、hooks |
| 端口 contracts/ports | architecture、merge、hooks | snapshot、guard、runner、worktree、ledger、lead、review | typed 交接、权限、不可变快照与停止状态。receipt、integration、architecture、review_fence、deps 交叉评审 |
| 命令语法、回执与 MCP contracts/cli | system、receipt、integration | 策略和端口 | 18 命令语法、15 工具完整 Schema、解码、投影与超限。catalog、hooks、receipt、report 交叉评审 |
| 编排 boxes/conductor 和中继 boxes/agy_relay | review_fence、coverage | 原规则资产、LeadPort | 树身份、队长通信、用量与冷清收。source、receipt |
| 事实账本 boxes/fact_ledger | report | FactLedgerPort、原子写入、模型计量 | JSONL 尾行恢复、幂等、投影和并发追加。unit、catalog、主 |
| 守卫 boxes/security_guard | architecture、review_fence | SecurityGuardPort、守卫策略和路径 | 身份、分支锁、路径、命令、审批与宿主拦截。system、architecture、review_fence 交叉评审 |
| 运行器协议和客户端 boxes/codex_runner | source、hooks | CodexRunnerPort、严格帧、审批与超时 | 帧上限、用量、乱序、发送/停止和流复用。report、deps |
| 运行器目录与池 boxes/codex_runner | deps、system | 工具目录和档位、准入、守护进程与回收 | 隔离目录、池状态、争用及停止未知保留占用。hooks、source |
| 工作树状态、编排、计划 boxes/worktree_occ | merge | WorktreeOccPort、快照、记录、spec 与 status | 真实分支、重启及活跃/历史视图。candidate、inventory |
| Git、候选、快照及 COW 隔离 boxes/worktree_occ | candidate、catalog | 引用、对象、保护规则和临时检出 | 基线、树、模式、失败不改源与清理。coverage、unit |
| 租约与委派 boxes/worktree_occ | inventory | 锁序、状态、主机与分支绑定 | 抢占冲突、停止未知、孤儿恢复、权限再验证。coverage、candidate |
| 上下文、回合与预算 boxes/worktree_occ | affected | 固定基线、编辑原语、WorkerBudgetPort | 补读边界、重试上限、无重复交付。receipt、merge |
| 验测与审查交接 boxes/worktree_occ | unit | 验测契约、候选与审查快照 | 超时、读写范围、复验、解除锁后运行和失败证据。merge、receipt |
| 吸纳、变基、合入与恢复 boxes/worktree_occ | coverage | 状态、日志、快照、审查与确认端口 | 陈旧 CAS、故障轨迹、分组合入及保留脏改动。candidate、merge |
| 回收 boxes/worktree_occ | catalog | 引用与活跃租约、永久证据 | 四桶、干跑零造锁、冷归档、保留活跃委派。inventory |
| 审查 boxes/review_engine | receipt | ReviewPort、守卫、验测、模型和账本端口 | 预检、提示词、模式、信封、归档与新鲜度。architecture、unit |
| 总装 assembly 和发布 | 主、integration、receipt、report、coverage、system | 容器、CLI、MCP、输出、宿主与快照 | 真实二进制、发布完整性、钩子、失败恢复。各接口非作者交叉评审 |
| 测试 tests/integration、tests/system、tests/fixtures | 各单元负责人、主 | 已冻结契约与真实 Git | 原版对照、端到端、清理、历史与竞态。主及非作者复核 |

## 验收矩阵

[原 16 项检查和 15 组套件](../tests/suites.json)逐项记录触发条件、适用行为、排除项和反例。业务单元按 [迁移登记](../tests/fixtures/migration/) 关联原模块、所属套件、冻结样本、包契约用例和跨层入口。启用部分单元不代表整套已通过。登记前的树按原有规则复验。对拍预期由固定提交公开入口产生，动态值仅按已登记规则处理。

| 接口或工作流 | 入口与数量 | 成功判据 | 必测失败 |
|---|---|---|---|
| 分支与协作 | branch、delegate、submit、wait、abort、lead | 契约、身份、租约与回执关联一致 | 锁冲突、陈旧提交、中止、重启和停止未知 |
| 工兵与交付 | run、reverify、update-spec、recast、land-batch | 读写集、基线、候选树、验证与吸纳一致 | 过期票据、保护范围、部分失败及原子恢复 |
| 交互与观察 | exec、consult、status、gc | 只读、历史过滤、诊断、清理结果可追溯 | 无效授权、截断、活跃任务保护 |
| 审查与合流 | review、merge-main、merge-branch | 验测与审查同提交，逐次人工确认和永久证据 | 缺授权、过期、审查不通过、未结租约 |
| MCP 16.0 | 以上除 lead、recast、gc 的 15 个工具 | stdio 协议、参数、Schema、超时、输出、退出码同源 | 非法请求、取消、超限、版本不符和重连接续 |
| 发布与宿主 | 原版双快照、项目钩子、池和作业进程 | 干净候选、排空、原子切流、读写隔离 | 脏工作区、途中退出、旧进程写入与资源释放 |
| 外部验收 | 真实 Agent 及原版只读 Observer | 同一任务和提交的生成、评审、终态与观察前后磁盘一致 | 模型无证据、旧数据、缺事件或观测端写回都不能签收 |

确定性程序按固定输入验证控制权、文件、语法、状态机和合入门禁，记录工具版本、输入和独立耗时。真实模型另记录任务、语义结论、等待时间、Token 和费用。缺少真实证据时保持待验。独立审查确认后在同一候选清理并重跑历史与全部层级，原版 Python 仓和用户配置始终只读。
