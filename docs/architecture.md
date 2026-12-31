# BBX-GO 架构与模块归属

对照 Python 基线 `34b70c13aa33e8052f001f2d97695b91aea87f88` 的 `docs/architecture.md` 和 `AGENTS.md`。四层业务仍待迁移。当前交付的是 [Go 架构检查器](../internal/check/architecture/architecture.go) 和[正反例](../internal/check/architecture/architecture_test.go)。版本边界见[迁移约定](migration.md)。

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

`contracts/primitives/` 仅使用标准库、本层与 `vocab/`。严格 JSON 归 `json_strict`，原子写归 `atomic_io`，环境清理归 `runtime_env`，批量编辑与上下文行段归 `batch_edits`，路径归属归 `path_rules`。

原语的导出函数、类型和常量在生产层只允许一处声明。方法归接收者，不参与跨包同名判定。首次新增或迁移原语时须提供至少两个跨层或跨盒调用方，并评审改名副本和职责重叠。名称检查无法证明两段代码的语义不同。

## 检查入口和证据边界

`architecture.Check(root)` 按目录认领 Go 文件，解析包括未激活标签与单测在内的导入和声明，不执行候选代码。错误指出文件、依赖或重复声明的位置。外部依赖白名单与实际编入的依赖由依赖围栏另验。

- `vocab` 使用检查器的 `purePackages` 白名单。禁止内建打印和点导入 `fmt`，仅允许 `Sprint`、`Sprintf`、`Sprintln`、`Errorf`。别名受同一约束。新依赖先复核纯值用途并补反例。
- `cmd/bbx-check` 与 `internal/check` 是独立工程工具。产品和工具互不导入。生产代码不能导入 `testing` 及其子包。单测放在所属包的 `*_test.go`，沿用该包边界。
- `tests/integration` 可调用工具、总装、契约和值对象的公开入口。`tests/system` 仅观察真实进程和磁盘结果，不导入本仓包。`experiments` 可调用总装、契约和值对象，不能接入生产依赖。
- 运行时仍须用黑盒测试、回执与评审核对最小交接值、状态所有权、私有存储、跨盒持锁和间接 I/O。静态结果不能证明这些行为。模型生成内容和语义评审单独记录，程序按固定规则核对导入、证据与合入条件。
