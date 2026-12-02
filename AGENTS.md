# AGENTS.md — BBX V10 四层黑盒协同工程军规

立项新功能前必读 [docs/philosophy.md](docs/philosophy.md)；改动模块边界或公开契约前必读 [docs/architecture.md](docs/architecture.md)；设计取舍归 [.agents/notes/](.agents/notes/)；逃逸事故复盘归 [docs/postmortem/](docs/postmortem/)。`CLAUDE.md` 为指向本文件的相对软链，只编辑本文件。

## 四层单向拓扑与 4 条生死法则（N02 §2.4）

- **四层物理布局**：`vocab/`（极薄跨盒纯值 ID 与 `BbxError`，仅导标准库）→ `contracts/`（能力接缝 IR 与事件账本 IR，仅导标准库与 `vocab/`）→ `boxes/`（互相不可见的黑盒实现群）← `assembly/`（唯一认识全部具体黑盒的总装根）。
- **禁跨盒直连与禁旧仓回流**：各黑盒目录严禁导入其他黑盒或 `assembly/`；`boxes/conductor/` 必须保持 0 行 Python；`boxes/posthoc_steward/` 严禁被主流程模块导入（仅准 `assembly/steward_cli.py` 与 `assembly/build_release.py` 引用）；严禁在新四层导入旧仓模块或残留 `--backend` 标志、意图侧车文件及 `codex-blackbox` 旧安装目录名（由 `scripts/checks/check_box_boundaries.py` 强拦）。
- **唯一安全真理源**：主机路径红线、三态会话认证、槽 2 单调裁决、`git_fence` 与 RPC 审批统一收敛于 `boxes/security_guard/`，禁止在其他黑盒重复定义安全常量（由 `scripts/checks/check_guard_ssot.py` 强拦）。
- **跨盒纯值与黑盒零侵入**：跨盒只传不可变数据类、不透明 ID 与显式注入回调，严禁跨盒共享内部锁或测试后门分支（由 `scripts/checks/check_no_test_backdoors.py` 强拦）。

## 文档写作铁律与生成区

- **HEAD 独立可解**：现状文档与代码注释只用现在时描述当前契约与反事实不变量，严禁残留阶段代号或会话视角；受管 Markdown 正文散文保持一段一物理行。
- **生成区零手抄**：[README.md](README.md) 中的 `bbx` 子命令表统一由 `python3 -B scripts/gen_cli_reference.py --write` 从 `contracts/cli_contract.py` 生成。

## 静态围栏与门外双级验收命令

```bash
python3 -B scripts/checks/check_box_boundaries.py
python3 -B scripts/checks/check_guard_ssot.py
python3 -B scripts/checks/check_no_test_backdoors.py
python3 -B -m unittest discover -s tests/contracts -p "test_*.py"
python3 -B -m unittest discover -s tests/assembly -p "test_*.py"
```
