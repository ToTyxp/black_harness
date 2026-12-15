# AGENTS.md — BBX V10 四层黑盒协同工程军规

立项新功能前必读 [docs/philosophy.md](docs/philosophy.md)；改动模块边界或公开契约前必读 [docs/architecture.md](docs/architecture.md)；设计取舍归 [.agents/notes/](.agents/notes/)；逃逸事故复盘归 [docs/postmortem/](docs/postmortem/)。

## 四层单向拓扑、事前事后分层与 5 条生死法则（N02 §2.4）

- **四层布局**：`vocab/`（跨盒纯值 ID 与 `BbxError`，仅标准库）→ `contracts/`（能力与账本 IR，仅标准库与 `vocab/`）→ `boxes/`（互不可见黑盒群）← `assembly/`（唯一总装根）。
- **事前主干与仓外事后彻底解耦**：本仓仅维护事前三件套——`bbx-runtime`、`bbx-conductor`（0 行 Python）与 `bbx-observer`（永久零写接口）；一切事后离线治理与架构图谱彻底剥离出本仓，由仓外独立工具以无锁只读协议消费追加事实账本与 Git 元数据。全仓禁跨盒导入、禁导入已退役的 `boxes.posthoc_steward` / `boxes.arch_atlas` / `contracts.atlas_contract` / `assembly.steward_cli`，禁残留 `--backend`、意图侧车与 `codex-blackbox`（`scripts/checks/check_box_boundaries.py` 强拦）。
- **唯一安全真源**：安全策略仅按 `guard-policy.json` 与 `contracts/guard_contract.py` 的 Schema 扩展，由 `boxes/security_guard/` 独占凭据红线、三态认证、槽 2 裁决、`git_fence`、回合沙箱签发与 RPC 审批（`scripts/checks/check_guard_ssot.py` 强拦）。
- **唯一审查真源**：审查规则仅按 `review-policy.json` 与 `contracts/review_contract.py` 的 Schema 扩展，由 `boxes/review_engine/` 独占前置硬检、模式选择、信封构造与报告裁决（见下方审查真源检查命令）。
- **纯值与零侵入**：跨盒仅传不可变数据类、不透明 ID 与回调，禁跨盒锁与测试后门（`scripts/checks/check_no_test_backdoors.py` 强拦）。
- **单轨无静默兼容降级**：严禁擅自保留兼容层或静默回退双轨；任何确需保留的兼容或降级路径必须事先向用户报备并留档。

## 两套正交门禁

- **事前合入前阻断门禁**：`scripts/checks/` 静态围栏（边界、安全真源、零后门、`check_repo_layout.py`、`check_docs_and_notes.py`）、`tests/contracts/` 契约考卷、`tests/assembly/` 只读快照冒烟与 `2 MiB`/越界提交钩子；不通过严禁合入 `main`。
- **事后仓外离线治理边界**：一切死代码棘轮、减法巡检、文稿归档与架构蓝图完全留在仓外独立工具（如 `repo-steward`）异步运行，永不回灌本仓代码或阻塞主流程；本仓仅经 `boxes/fact_ledger/` 与共享 Git 目录元数据暴露无锁只读事实。

## 文档铁律与生成区

- **HEAD 独立可解**：现状文档与注释仅用现在时描述契约与不变量，禁留阶段代号或会话视角；受管 Markdown 正文保持一段一物理行。
- **生成区零手抄**：[README.md](README.md) 子命令表由 `python3 -B scripts/gen_cli_reference.py --write` 从 `contracts/cli_contract.py` 生成。

## 事前静态围栏与门外双级验收命令

```bash
python3 -B scripts/checks/check_box_boundaries.py
python3 -B scripts/checks/check_guard_ssot.py
python3 -B scripts/checks/check_model_policy.py
python3 -B scripts/checks/check_review_ssot.py
python3 -B scripts/checks/check_no_test_backdoors.py
python3 -B scripts/checks/check_repo_layout.py
python3 -B scripts/checks/check_docs_and_notes.py
python3 -B scripts/gen_cli_reference.py --check
python3 -B scripts/checks/check_mcp_schemas.py
python3 -B -m unittest discover -s tests/contracts -p "test_*.py"
python3 -B -m unittest discover -s tests/assembly -p "test_*.py"
```
