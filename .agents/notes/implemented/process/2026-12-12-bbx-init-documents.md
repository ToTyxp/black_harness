# 文档独立接入与工作区查阅

Status: implemented

## Problem

资料仓和软件仓都需要让进入工作区的 Agent 找到原始依据。不同项目的领域定案、决策和事故复盘归属不同。已有文档或工具登记都不能证明维护者选择了哪个工作树、哪些文件允许进入人工确认的写入流程。

## Decision

[`/bbx-init`](../../../skills/bbx-init/SKILL.md) 按任务整理文档职责，主工作树独立保留查阅 Skill。本机完成标识只存在于共享 Git 目录。程序核对文件版本、主分支、路径、格式预算和本地隔离。Agent 判断归属、冲突和必要的补缺内容。用户先看差异再授权。

## 接入契约

[标准库脚本](../../../skills/bbx-init/scripts/bbx_init.py) 在规划时只读检查主工作树和 Git 状态并生成逐文件差异。应用时在共享 Git 目录上串行复核同一份预览，先验收仓内入口、Skill 与个人文件隔离，再写本地完成标识。失败时只恢复本次写成且未经外部改动的文件。审批由人完成，差异编号只校验版本。

`<git-common-dir>/bbx/docs-init.json` 是唯一的本机文档接入标识，权限为 `0600`。版本 1 的 `repo_key` 取共享 Git 目录真实路径的 UTF-8 SHA-256 前 12 个十六进制字符。`main_worktree` 记录主检出真实路径，`branch` 固定为 `main`，`baseline_oid` 为完整提交号或未产生首次提交时的空串。若工作树已完成接入，后继提交在职责、权限、技能及入口未变时保留原始基线。`skill_path` 与 `skill_sha256` 标明工作区技能和生成内容，`options` 复用已审阅的职责和限制。

`write_enabled` 控制是否允许进入后续人工确认。`documents` 逐文件记录 `path`、`category` 和 `access`，仅 `edit` 允许共享文档更新，`local` 限受 Git 排除的个人文件，`read` 只供查阅。`templates` 用 `directory`、`category`、`source` 确定新增文档的位置与范例。仓外工具对标识只读，既有禁止回灌条款优先。该技能独立于三件套，不在运行时主流程执行。

## Alternatives considered

**绑定工程门禁。** [跨语言治理提案](../../proposed/architecture/2026-12-04-bbx-init-first-principles-skill.md) 一并考虑了工程门禁。单独整理资料库的文档时，没有充分依据在目标仓新增 Makefile。

**由仓外工具登记直接开通。** 发现仓库和审阅文档是独立的决定，普通登记没有具体的文档授权依据。

**工作区每次启动都读取全部笔记。** 这会让历史方案和现行约束挤在一起。按任务选择依据能保留来源并减少无关材料。

## Consequences

换机器可以直接查阅随仓库共享的 Skill。本地接入状态需要在新克隆中复核，默认保持只读。明确禁止回灌的仓库保持这一限制。缺少模板和存在权限冲突时，宁可不开放新增。用[隔离仓库测试](../../../../tests/assembly/test_bbx_init.py)验证签发、重放、冲突与失败恢复。
