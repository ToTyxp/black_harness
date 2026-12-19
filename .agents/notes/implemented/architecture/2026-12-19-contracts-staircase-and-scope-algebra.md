# 契约四子包单向阶梯、双层正交路径代数与控制面强类型契约

Status: implemented

## Decision

在维持 `vocab/ → contracts/ ← boxes/ ← assembly/` 四层单向拓扑且不新增顶层目录的前提下，`contracts/` 内部收口为单向依赖的四个专责子包，顶层除 `contracts/__init__.py` 外零散落模块且不保留旧路径兼容转发层：`contracts/primitives/` 承载至少两个跨盒或跨层调用方共用的确定性算法底座（`json_strict.py`、`atomic_io.py`、`schema.py`、`path_rules.py`、`runtime_env.py`），仅依赖标准库、`vocab/` 与自身；`contracts/policies/` 与仓根三份策略 JSON 一一对应（`guard_policy.py`、`model_policy.py`、`review_policy.py`），将策略 Schema 与加载器从能力端口契约中彻底剥离，仅依赖标准库、`vocab/` 与 `contracts/primitives/`；`contracts/ports/` 收纳六大黑盒能力 `Protocol`、跨界控制面不可变数据类与跨语言公开脱敏视图（`worktree_contract.py`、`guard_contract.py`、`review_contract.py`、`runner_contract.py`、`ledger_contract.py`、`lead_contract.py`、`observer_contract.py`）；`contracts/cli/` 收拢对外 CLI 语法、MCP 参数投影与生产者有界回执编码（`cli_contract.py`、`_cli_grammar.py`、`_cli_options.py`、`_cli_mcp.py`、`receipt_contract.py`），仅单向消费下层 `primitives`、`policies` 与 `ports`。

`vocab/ids.py` 统一持有 `HEADS_PREFIX`、`MAIN_REF`、`DELEGATION_BRANCH_SEP` 与纯语法分支引用转换及 `--dep-` 委派分隔符谓词，`vocab/protocol.py` 统一持有不可调协议退出码与 `.git/bbx/` 磁盘布局常量。`contracts/primitives/path_rules.py` 将正向写所有权代数与单向保护围栏解耦为两层正交原语：第一层 `ScopeAtom` 表达全域 `**`、精确文件路径、仅授权至少一层后代文件的字面目录子树 `dir/**` 及字面目录加末段受控通配，以代表词包含证明执行子集与严格缩圈校验，并以目录段对齐加末段 `0-1 BFS` 判定并发写范围相交与最短反例路径；第二层 `matches_path_globs` 先按通配语法分词，再仅对字面单元做 `NFD + casefold` 归一化，按可达折叠偏移集（reachable folded offsets）执行无回溯 `O(L·M)` 状态集递推匹配（字符类与保护态 `?` 同时按 `NFC` 规范单元推进变长折叠跨度），彻底消除字符集折叠裂变误配漏洞，同时内置 `.git`、`.jj`、`.task-tmp` 元数据禁区谓词。`boxes/worktree_occ/hooks/`（含双位置可信包根引导与 `120000` 软链解析目标越界检查）与 `boxes/review_engine/preflight.py` 共享该底座。

`contracts/ports/worktree_contract.py`、`contracts/ports/observer_contract.py` 与 `contracts/ports/guard_contract.py` 按“控制面强类型、透传展示面零拷贝字典”划清交接边界：收紧 `TicketBinding` 与 `LeaseTicket`，定义冻结不可变的 `SubmitResult`（构造期强验 `replayed: bool`、整批 `lease_id` 非空唯一与 `generation >= 1`）、`VerifyResult`、`MergeReceipt` 及脱敏锁死字段集且禁止暴露 `instance_id` 的 `ObserverWorktreeStatus`（集中定义于 `observer_contract.py` 并由各端口契约重导出），并在 `BranchWorktreeStatus` 携带分支活跃工兵写范围快照供安全守卫隔离队长直改；其余仅服务 CLI 透传打印的回执维持原生字典，避免无业务校验收益的空气包装。

## Alternatives considered

- 在 `contracts/` 顶层保留旧模块名的 `import *` 转发垫片：会长期纵容新旧导入路径双轨并存，削弱静态边界门禁对子包单向阶梯的约束力，故一次性单轨迁移全仓导入、脚本与发行预检清单。
- 用单一 `fnmatch` 或整串先 `NFD + casefold` 再匹配的通配器同时承担 `allow` 写租约与 `protect` 红线匹配：单层通配既无法精确判定 `*_a.py` 与 `*_b.py` 并发不相交或给出反例路径，也会让 `dir/**` 误授权覆写目录节点本身，且整串前置折叠会把 `[é]` 裂变为多字符集合误配字母 `e`。
- 将 `WorktreeOccPort` 全部三十余个方法返回值一律包装为数据类：大量仅由 CLI 序列化打印的状态与诊断字典并不跨盒参与控制流裁决，全量包装只会制造双向转换样板代码而无安全性增益。
