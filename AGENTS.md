# AGENTS.md — BBX V10 四层黑盒协同工程军规

立项新功能前必读 [docs/philosophy.md](docs/philosophy.md)；改动模块边界或公开契约前必读 [docs/architecture.md](docs/architecture.md)；设计取舍归 [.agents/notes/](.agents/notes/)；逃逸事故复盘归 [docs/postmortem/](docs/postmortem/)；有状态资源生命周期归 [docs/lifecycle.md](docs/lifecycle.md)；稳定基线与回滚规范归 [docs/rollback.md](docs/rollback.md)。

## 四层单向拓扑与工程约束（N02 §2.4）

- **四层布局**。`assembly/`（唯一总装）→ `boxes/`（互不可见）→ `contracts/` → `vocab/`（仅标准库）。
- **契约阶梯**。`contracts/` 顶层仅留 `__init__.py` 与四子包，仅向下导入（`cli → ports → policies → primitives`）。原语仅依赖标准库、`vocab/` 与自身，AST 锁定唯一归属。严格 JSON 归 `json_strict`，原子写归 `atomic_io`。
- **范围正交**。`contracts.primitives.path_rules` 用 `ScopeAtom` 判写所有权。`protect` 只拒写，不释放并发占位。保护模式先分词，再对字面量做 NFD + casefold。
- **事前与事后解耦**。发布快照仅导出 `bbx-runtime` 与 `bbx-conductor`（零 Python）两件套。顶层 `bbx-observer/` 是四层之外的独立只读 Node.js 前端，零写接口，禁调用 `bin/bbx`。禁跨盒导入，禁引用退役的 `boxes.posthoc_steward`、`boxes.arch_atlas`、`contracts.atlas_contract`、`assembly.steward_cli`、`--backend`、意图侧车与 `codex-blackbox`。
- **安全真源**。`guard-policy.json` 与 `contracts/policies/guard_policy.py` 定义策略。`boxes/security_guard/` 独占凭据红线、三态认证、槽 2 裁决、`git_fence`、回合沙箱签发与 RPC 审批。
- **审查真源**。`review-policy.json` 与 `contracts/policies/review_policy.py` 定义规则。`boxes/review_engine/` 独占前置硬检、模式选择、信封构造与报告裁决。
- **公开契约**。跨盒按 `contracts/ports/` 传不可变数据类、不透明 ID 与回调。模型按 Codex 官方协议与任务信封保留意图、假设与裁决。禁私读邻盒存储、跨盒锁与测试后门。
- **工兵只读**。`worker:readonly` 禁 Shell 与工作树访问。工兵按冻结 `base_sha` 请求 `need_context` 或返回 `edits`。宿主按 `batch_edits` 合成纯 Git 候选树并隔离验测。
- **单轨**。兼容或降级须事先向用户报备并留档。禁静默回退。

## 防退化编码铁律

1. **源头闭合，禁下游拆补**。跨盒、跨进程、跨语言交接用 `frozen dataclass`。生产端按 `receipt_contract` 在序列化前限幅，消费端拒收违规数据。禁事后裁剪字节或字符串、手抄投影白名单与空 `catch` 吞错。
2. **耦合下沉，禁局部打洞**。互引时下沉共享纯数据或路径运算，禁函数内延迟盒内导入。确定性逻辑有至少两个跨盒或跨层调用方才提入 `contracts/primitives/`，满足即提取并删净副本。
3. **单轨，联动阈值公式化**。禁无实证双形状兜底与盲目重试。宿主环境归 `runtime_env.py`，可调策略归 `*-policy.json`，禁业务代码用 `.get()` 默认值掩盖缺项。固定协议与 `.git/bbx/` 布局归 `vocab/protocol.py`。外层超时按内层时限加余量推导。
4. **按范围、状态与历史选修法**。仅限单个叶函数、零新增镜像/别名/侧表、本分支首次修该接缝且热点复杂度不恶化时才局部修补，盒内重复逻辑同盒提取，跨层补丁或重复修补升级为单盒内聚重铸，窄写集迫使结构失真时工兵停手并以 `SCOPE_BLOCKED:` 开头回报。

## 两套正交门禁

- **事前门禁**。静态围栏、`tests/contracts/` 单盒契约、`tests/assembly/` 只读快照冒烟与 `2 MiB`/越界提交钩子不通过，禁止合入 `main`。
- **仓外治理**。仓外工具无锁只读追加事实账本与 Git 元数据，异步巡检死代码、归档文稿与生成架构图，不回写本仓或阻塞交付。

## 文档铁律与生成区

- **HEAD 独立可解**：现状文档与注释仅用现在时描述契约与不变量，禁留阶段代号或会话视角；受管 Markdown 正文保持一段一物理行，删去真实冗余后仍超 `doc-budgets.json` 上限时向用户申请调高预算，禁为凑字数损伤可读性。
- **文档治理**。先读[文档标准](docs/AGENTS.md)，编写与审稿用 [bbx-doc-writing](.agents/skills/bbx-doc-writing/SKILL.md)，新增或整理决策笔记用 [bbx-archive-notes](.agents/skills/bbx-archive-notes/SKILL.md)。
- **生成区零手抄**。`make gen` 生成 [README.md](README.md) 子命令表与 [架构代码真源清单](docs/architecture.md)。

## 事前静态围栏与门外双级验收命令

```bash
make gen
make check-fast
make check
```
