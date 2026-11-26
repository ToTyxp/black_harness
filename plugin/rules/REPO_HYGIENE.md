---
trigger: model_decision
description: 仅当用户明确口头要求整理仓库时激活。禁止自动打扰、派子编队或深读全仓业务代码。
---

# BBX V9.0 按需仓管规程

仓库整理仅在用户明确要求时由主控执行。下列根目录文件平时默认零读取。

## 根目录文件 Schema

| 文件 | 落点 | 内容 |
| --- | --- | --- |
| `README.md` | Git | ≤100 行对外门面，说明用途、快速开始与公开入口。 |
| `ARCHITECTURE.md` | Git | ≤120 行，含高层简图、四列黑盒职责表（模块 ID、一句话只管什么、明确不管什么、上游 -> 下游）和 3~5 条全局红线。省略行号级实现细节。 |
| `TODO.md` | 本地 | 短任务队列，任务完成即删。 |
| `IDEAS.md` | 本地 | 一句话灵感本，每条只记一个想法。 |
| `LEARNINGS.md` | 本地 | 暂存 `/learn` 和会话高价值纠偏提炼的经验，合入后清理对应条目。 |

`TODO.md`、`IDEAS.md` 和 `LEARNINGS.md` 一并用 `.git/info/exclude` 隔离。全局 `core.excludesFile` 可继续用于通用个人忽略项。共享 `.gitignore` 仅记录团队共用的忽略项。

`/learn` 或会话高价值纠偏提炼出的经验一律先写入工作区本地 `LEARNINGS.md`，平时零常驻读取。未经用户显式允许，严禁直改 `AGENTS.md` 或全局规则。仅当用户显式允许合并时，主控才从 `LEARNINGS.md` 提炼合入项目根 `AGENTS.md`，供 Gemini 与 Codex 共读（属 BBX 插件机制的经验归口母仓 `plugin/` 演进）。合并时改旧替新，用自然语言写约束，禁堆死板硬编码。合入后清理 `LEARNINGS.md` 中已合入条目。

## 三步 O(1) Git 整理

1. 用 `git status -s` 快查改动，以 `git ls-tree --name-only HEAD` 看已提交的根目录，用 `git check-ignore -v TODO.md IDEAS.md LEARNINGS.md` 确认本地忽略来源。
2. 仅在共享 `.gitignore` 补明确应忽略的大资产、构建产物与密钥规则。本地三份缺少工作区忽略项时补 `.git/info/exclude`。
3. 仅补表中缺失的根目录文件骨架。疑似废旧文件或大文件只列清单交用户确认，保留原文件等待决定。
