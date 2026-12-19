# AGENTS.md — BBX V10 四层黑盒协同工程军规

立项新功能前必读 [docs/philosophy.md](docs/philosophy.md)；改动模块边界或公开契约前必读 [docs/architecture.md](docs/architecture.md)；设计取舍归 [.agents/notes/](.agents/notes/)；逃逸事故复盘归 [docs/postmortem/](docs/postmortem/)。

## 四层单向拓扑与工程约束（N02 §2.4）

- **四层布局**。依赖方向为 `assembly/`（唯一总装根）→ `boxes/`（互不可见）→ `contracts/` → `vocab/`（纯值 ID 与 `BbxError`，仅标准库）。
- **契约阶梯**。`contracts/` 顶层仅留 `__init__.py` 与四子包，跨包仅向下导入。自底向上为 `primitives`（确定性原语）、`policies`（三策略 Schema 与加载）、`ports`（能力与不可变交接）、`cli`（命令与 MCP 投影）。原语仅依赖标准库、`vocab/` 与自身，须有至少两个跨盒或跨层调用方，AST 门禁锁定唯一所有者。严格 JSON 与原子写分别归 `json_strict`、`atomic_io`。
- **范围正交**。`contracts.primitives.path_rules` 用 `ScopeAtom` 判写所有权。`protect` 只拒写，不释放并发占位。保护模式先分词，再对字面量做 NFD + casefold。
- **事前与事后解耦**。本仓仅维护 `bbx-runtime`、`bbx-conductor`（零 Python）与 `bbx-observer`（零写接口）。禁跨盒导入，禁引用退役的 `boxes.posthoc_steward`、`boxes.arch_atlas`、`contracts.atlas_contract`、`assembly.steward_cli`、`--backend`、意图侧车与 `codex-blackbox`。
- **安全真源**。`guard-policy.json` 与 `contracts/policies/guard_policy.py` 定义策略。`boxes/security_guard/` 独占凭据红线、三态认证、槽 2 裁决、`git_fence`、回合沙箱签发与 RPC 审批。
- **审查真源**。`review-policy.json` 与 `contracts/policies/review_policy.py` 定义规则。`boxes/review_engine/` 独占前置硬检、模式选择、信封构造与报告裁决。
- **公开契约**。总装与盒内实现对齐 `contracts/ports/`，跨盒仅传不可变数据类、不透明 ID 与回调。模型按 Codex 官方协议与任务信封交接，保留意图、假设与裁决。禁私读邻盒存储、手抄白名单、跨盒锁与测试后门。
- **单轨**。禁静默回退。保留兼容或降级路径须事先向用户报备并留档。

## 两套正交门禁

- **事前门禁**。静态围栏、`tests/contracts/` 单盒契约、`tests/assembly/` 只读快照冒烟与 `2 MiB`/越界提交钩子不通过，禁止合入 `main`。
- **仓外治理**。仓外工具无锁只读追加事实账本与 Git 元数据，异步巡检死代码、归档文稿与生成架构图，不回写本仓或阻塞交付。

## 文档铁律与生成区

- **HEAD 独立可解**：现状文档与注释仅用现在时描述契约与不变量，禁留阶段代号或会话视角；受管 Markdown 正文保持一段一物理行。
- **生成区零手抄**。[README.md](README.md) 子命令表由 `python3 -B scripts/gen_cli_reference.py --write` 从 `contracts/cli/cli_contract.py` 生成。

## 事前静态围栏与门外双级验收命令

```bash
python3 -B scripts/checks/check_box_boundaries.py
python3 -B scripts/checks/check_primitives_ssot.py
python3 -B scripts/checks/check_guard_ssot.py
python3 -B scripts/checks/check_model_policy.py
python3 -B scripts/checks/check_handoff_contracts.py
python3 -B scripts/checks/check_review_ssot.py
python3 -B scripts/checks/check_no_test_backdoors.py
python3 -B scripts/checks/check_repo_layout.py
python3 -B scripts/checks/check_docs_and_notes.py
python3 -B scripts/gen_cli_reference.py --check
python3 -B scripts/checks/check_mcp_schemas.py
python3 -B -m unittest discover -s tests/contracts -p "test_*.py"
python3 -B -m unittest discover -s tests/assembly -p "test_*.py"
```
