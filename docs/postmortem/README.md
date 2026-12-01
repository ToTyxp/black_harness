# Postmortems（逃逸事故复盘与门禁追溯）

本目录是全仓唯一记录故障排查时间线与逃逸原因的位置，专门复盘已合入主干、发布快照或影响真实运行的隐蔽系统性缺陷。

## 命名与必填结构

复盘文档统一命名为 `docs/postmortem/<NNNN>-<slug>.md`，必须包含以下两个二级章节并由 `scripts/checks/check_docs_and_notes.py` 自动校验：

- **`## Executive summary`**：一段话直白交代坏了什么、真实根因、为何现有单测与门禁漏检，以及沉淀的长期防线。
- **`## Guardrails`**：明确列出同变更落地的防复发机械守卫或真实入口回归测试，且必须包含至少一个指向 `scripts/checks/` 或 `tests/` 内真实文件的相对链接。
