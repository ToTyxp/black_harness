---
description: "新增或审查逃逸事故复盘时，查阅文件命名、必填章节与防复发门禁的引用要求。"
kind: "postmortem-index"
---
# Postmortems（逃逸事故复盘与门禁追溯）

本目录是全仓唯一记录故障排查时间线与逃逸原因的位置，专门复盘已合入主干、发布快照或影响真实运行的隐蔽系统性缺陷。

## 命名与必填结构

复盘文档统一命名为 `docs/postmortem/<NNNN>-<slug>.md`，必须包含以下两个二级章节并由 `scripts/checks/check_docs_and_notes.py` 自动校验：

- **`## Executive summary`**：一段话直白交代坏了什么、真实根因、为何现有单测与门禁漏检，以及沉淀的长期防线。
- **`## Guardrails`** 列出随修复落地的防复发检查或入口回归测试。至少用一个相对链接指向 `scripts/checks/` 下的守卫文件或有实际用例的 `tests/suites.json#<suite-id>`，例如[仓库围栏测试](../../tests/suites.json#repo-fences)。图片和未使用的引用定义不计入。
