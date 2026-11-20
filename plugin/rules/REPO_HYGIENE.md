---
trigger: model_decision
description: 仅当用户明确口头要求整理仓库时激活。禁止自动打扰、派子编队或深读全仓业务代码。
---

# BBX V8.0 按需仓管规程

仅在用户明确要求整理仓库时由主控执行。四件套平时默认零读取。

## 根目录四件套 Schema

| 文件 | 落点 | 内容 |
| --- | --- | --- |
| `README.md` | Git | ≤100 行对外门面，说明用途、快速开始与公开入口。 |
| `ARCHITECTURE.md` | Git | ≤120 行，含高层简图、四列黑盒职责表（模块 ID、一句话只管什么、明确不管什么、上游 -> 下游）和 3~5 条全局红线。省略行号级实现细节。 |
| `TODO.md` | 本地 | 短任务队列，任务完成即删。 |
| `IDEAS.md` | 本地 | 一句话灵感本，每条只记一个想法。 |

本地两份优先用 `.git/info/exclude` 隔离，已有合适的全局 `core.excludesFile` 时复用。共享 `.gitignore` 仅记录团队共用的忽略项。

## 三步 O(1) Git 整理

1. 用 `git status -s` 快查改动，以 `git ls-tree --name-only HEAD` 看已提交的根目录，用 `git check-ignore -v TODO.md IDEAS.md` 确认本地忽略来源。
2. 仅在共享 `.gitignore` 补明确应忽略的大资产、构建产物与密钥规则。本地两份尚未隔离时补 `.git/info/exclude`，已有全局匹配则跳过。
3. 仅补缺失的四件套骨架。疑似废旧文件或大文件只列清单交用户确认，保留原文件等待决定。
