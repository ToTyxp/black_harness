# AGENTS.md — BBX V10 四层黑盒协同工程军规

立项新功能前必读 [docs/philosophy.md](docs/philosophy.md)；改动模块边界或公开契约前必读 [docs/architecture.md](docs/architecture.md)；设计取舍归 [.agents/notes/](.agents/notes/)；逃逸事故复盘归 [docs/postmortem/](docs/postmortem/)。

## 四层单向拓扑、事前事后分层与 4 条生死法则（N02 §2.4）

- **四层布局**：`vocab/`（跨盒纯值 ID 与 `BbxError`，仅标准库）→ `contracts/`（能力与账本 IR，仅标准库与 `vocab/`）→ `boxes/`（互不可见黑盒群）← `assembly/`（唯一总装根）。
- **事前事后完全分层**：事前主干层为 `bbx-runtime`、`bbx-conductor`（0 行 Python）与 `bbx-observer`（永久零写接口）；事后层（`boxes/posthoc_steward/`、`boxes/arch_atlas/`）仅经 `assembly/steward_cli.py` 与 `assembly/build_release.py` 导出 `bbx-steward`，严禁被主流程或其他黑盒导入且彼此零互引（经 `contracts/atlas_contract.py` 注入）。全仓禁跨盒导入、禁残留 `--backend`、意图侧车与 `codex-blackbox`（`scripts/checks/check_box_boundaries.py` 强拦）。
- **唯一安全真源**：凭据红线、三态认证、槽 2 裁决、`git_fence` 与 RPC 审批收敛于 `boxes/security_guard/`（`scripts/checks/check_guard_ssot.py` 强拦）。
- **纯值与零侵入**：跨盒仅传不可变数据类、不透明 ID 与回调，禁跨盒锁与测试后门（`scripts/checks/check_no_test_backdoors.py` 强拦）。

## 两套正交门禁

- **事前合入前阻断门禁**：`scripts/checks/` 静态围栏（边界、安全真源、零后门、`check_repo_layout.py`、`check_docs_and_notes.py`）、`tests/contracts/` 契约考卷、`tests/assembly/` 只读快照冒烟与 `2 MiB`/越界提交钩子；不通过严禁合入 `main`。
- **事后仓外离线治理门禁**：由 `bbx-steward` 在默认分支干净树异步运行，永不阻塞主流程——含 0-day 死代码棘轮、四态事件机减法巡检与文稿委托校验，以及 `boxes/arch_atlas/` 接口与拓扑增量体检（目标仓有 `scripts/checks/check_box_boundaries.py` 时仅子进程只读委托，不向 `contracts/` 回灌单仓规则）；只读视图由 `bbx-observer` 消费。

## 文档铁律与生成区

- **HEAD 独立可解**：现状文档与注释仅用现在时描述契约与不变量，禁留阶段代号或会话视角；受管 Markdown 正文保持一段一物理行。
- **生成区零手抄**：[README.md](README.md) 子命令表由 `python3 -B scripts/gen_cli_reference.py --write` 从 `contracts/cli_contract.py` 生成。

## 事前静态围栏与门外双级验收命令

```bash
python3 -B scripts/checks/check_box_boundaries.py
python3 -B scripts/checks/check_guard_ssot.py
python3 -B scripts/checks/check_no_test_backdoors.py
python3 -B scripts/checks/check_repo_layout.py
python3 -B scripts/checks/check_docs_and_notes.py
python3 -B -m unittest discover -s tests/contracts -p "test_*.py"
python3 -B -m unittest discover -s tests/assembly -p "test_*.py"
```
