# BBX-GO 架构与模块归属

对照 Python 基线 `34b70c13aa33e8052f001f2d97695b91aea87f88` 的 `docs/architecture.md` 和 `AGENTS.md`。[源码对照表](source-inventory.md)列出冻结版本的模块与 Go 归属，实际入口由[场景清单](../tests/suites.json)和[迁移登记](../tests/fixtures/migration/)绑定。编译依赖由 [Go 架构检查器](../internal/check/architecture/architecture.go)核对，见[正反例](../internal/check/architecture/architecture_test.go)。版本边界见[迁移约定](migration.md)。

## 四层导入方向

`assembly → boxes → contracts → vocab`。箭头表示可依赖的方向，允许跳过中间层。每一层都可以使用自身子包，Go 编译器检查循环依赖。

| 归属 | 职责与边界 |
|---|---|
| `assembly/` | 唯一总装。绑定公开 Port 与具体盒，负责 CLI、MCP、宿主和发布入口。 |
| `boxes/` | 各盒只依赖本盒、契约和值对象及获准的库。跨盒通过总装注入的 Port 交接。 |
| `contracts/` | 依次为 `cli → ports → policies → primitives`。只向下导入，顶层不放 Go 源文件。禁用具名包级变量，允许 `var _` 编译期接口检查。 |
| `vocab/` | 纯值 ID、协议、退出码、错误与布局。仅依赖本层和标准库的值运算，不执行 I/O。 |

例如，`boxes/worktree_occ` 如需守卫裁决，由总装把 `SecurityGuardPort` 绑定到 `boxes/security_guard`。工作树盒只接收冻结的交接值和公开能力。直接导入守卫实现的单测也会失败。

### 运行盒和公开端口

| 原版目录 | 归属和交接 |
|---|---|
| `boxes/agy_relay/` | 队长通信、中继与计量。经 `LeadPort` 返回 `LeadReply` 与用量。 |
| `boxes/codex_runner/` | 运行器、热池与回合。公开 `CodexRunnerPort`。 |
| `boxes/fact_ledger/` | 账本与观测事实。公开 `FactLedgerPort`。 |
| `boxes/review_engine/` | 审查路由、信封和裁决。公开 `ReviewPort`。 |
| `boxes/security_guard/` | 身份、授权与守卫裁决。公开 `SecurityGuardPort`。 |
| `boxes/worktree_occ/` | 工作树、候选、租约与验测。公开 `WorktreeOccPort` 和 `WorkerBudgetPort`。 |

`boxes/conductor/` 保留编排规则和提示词，不能以运行盒名义新增 Go 实现。原版 Observer 位于四层之外，只通过约定的只读入口验收。

### 原语所有权

`contracts/primitives/` 仅使用标准库、本层与 `vocab/`。严格 JSON 归 `jsonstrict`，对象字段校验归 `schema`，原子读写归 `atomicio`，环境投影归 `runtimeenv`，批量编辑与上下文行段归 `batchedits`，路径归属归 `pathrules`。文件名规范化依赖 `pathrules/unicodecanon` 的冻结字符数据。`pysource` 负责 Python 源码判例，`sourcemetrics` 和 `textbudget` 分别计算源码指标和文本预算。

原语的导出函数、类型和常量在生产层只允许一处声明。方法归接收者，不参与跨包同名判定。首次新增或迁移原语时须提供至少两个跨层或跨盒调用方，并评审改名副本和职责重叠。名称检查无法证明两段代码的语义不同。

## 运行时交接

- 运行时业务命令由 `assembly/container` 绑定端口。CLI 和 MCP 共用 `contracts/cli` 的命令、参数和回执规则。业务端只交回值，`assembly/egress` 负责协议输出与文件写入。命令行保留完整回执，MCP 通过受约束的字段投影提供工具结果。
- `contracts/ports/worktree/snapshot` 是分支身份和审查快照的共享值包。守卫通过绑定查询获取所需快照，工作树盒负责写入、租约、候选、验证与合入。验证阶段释放相应状态锁，准备写入时重新核验身份、读集和目标提交。
- `codex_runner` 拥有进程、协议、槽位和本轮停止证据。池中出现回合与工作树持久化绑定是两个事件。停止结果尚未得到确认时，保留对应占用与计费证据。MCP 断连后的重放按调用身份核对原票据。
- 工兵给出编辑或补读请求，审查模型给出语义报告。固定程序校验 Schema、范围、预算和验测回执，并将审查绑定到提交。主干合入还需当次人工确认。模型结论、确定性门禁与人的决定分别留证。
- 账本只追加和投影事实，原版 Observer 只读本轮真实数据。快照发布由 `assembly/release` 管理，包含运行时和 Conductor。项目注册、运行事件、用户授权与发布指针均由各自入口管理。

## 检查入口和证据边界

`architecture.Check(root)` 按目录认领 Go 文件，解析包括未激活标签与单测在内的导入和声明，不执行候选代码。错误指出文件、依赖或重复声明的位置。外部依赖白名单与实际编入的依赖由依赖围栏另验。

- `vocab` 使用检查器的 `purePackages` 白名单。禁止内建打印和点导入 `fmt`，仅允许 `Sprint`、`Sprintf`、`Sprintln`、`Errorf`。别名受同一约束。新依赖先复核纯值用途并补反例。
- `cmd/bbx-check` 与 `internal/check` 是独立工程工具。产品和工具互不导入。生产代码不能导入 `testing` 及其子包。单测放在所属包的 `*_test.go`，沿用该包边界。
- `tests/integration` 可调用工具、总装、契约和值对象的公开入口。`tests/system` 仅观察真实进程和磁盘结果，不导入本仓包。`experiments` 可调用总装、契约和值对象，不能接入生产依赖。
- 运行时仍须用黑盒测试、回执与评审核对最小交接值、状态所有权、私有存储、跨盒持锁和间接 I/O。静态结果不能证明这些行为。模型生成内容和语义评审单独记录，程序按固定规则核对导入、证据与合入条件。
