# AGENTS.md — BBX 母仓常驻工程军规

改动模块边界或公开接口前必读 [docs/architecture.md](docs/architecture.md)；编队调度与仓管规程见 [GEMINI.md](plugin/rules/GEMINI.md)、[WORKFLOWS.md](plugin/rules/WORKFLOWS.md) 与 [REPO_HYGIENE.md](plugin/rules/REPO_HYGIENE.md)。`CLAUDE.md` 为指向本文件的相对软链，只编辑本文件。

## 一事实一归属与写作铁律

- **唯一法定宿主**：现状拓扑与全局红线只归 [docs/architecture.md](docs/architecture.md)；设计取舍与被否决备选归 [.agents/notes/README.md](.agents/notes/README.md)；逃逸事故复盘与时间线只归 [docs/postmortem/README.md](docs/postmortem/README.md)；个人待办与纠偏暂存归本地隔离的 `TODO.md`、`IDEAS.md`、`LEARNINGS.md`。
- **HEAD 独立可解与反 CoT 泄露**：现状文档与代码注释只准用现在时写当前契约与反事实不变量（“若无 X 则会发生 Y”），严禁残留会话暗号、阶段代号或 PR 视角；正文散文保持一段一物理行。
- **生成区零手抄**：[README.md](README.md) 中的 `bbx.py` 子命令参数表由 `scripts/gen_cli_reference.py`（传入 `--write`）生成，严禁手工编辑生成区。

## 黑盒零侵入与事故转门禁（G.3）

- **黑盒零侵入**：所有测试替身与检查一律留在 `tests/` 和 `scripts/checks/` 门外，严禁在 `plugin/` 正式生产代码中添加测试环境分支或特判重抛后门（由 `scripts/checks/check_no_test_backdoors.py` 强拦）。
- **唯一安全真理源**：路径、命令与发布白名单统一收敛于 `plugin/guards/`，禁止在其他目录重复硬编码（由 `scripts/checks/check_guard_ssot.py` 强拦）。
- **可脚本化规则同变更入闸**：修复逃逸缺陷或新增可机械判定的约束时，必须同变更向 `scripts/checks/` 增补守卫并由外部单测喂入正反双样本自证；存量豁免由 `scripts/checks/ratchet.py` 单向棘轮纳管，只许 `--prune` 缩减，严禁新增豁免条目。

## 门禁与发布命令

```bash
make check-fast          # 秒级纯文件树检查（文档预算、链接、排版、禁词、生成区与伤痕守卫）
make check               # 全量门禁（check-fast + 历史棘轮/归档冻结 + 全量单测 + 快照回滚自检 + 抓包排练）
make install-patrol      # 安装每日北京时间 22:00 自动减法离线巡检 LaunchAgent
```
