# Agent Note: 试用链接只交付作品

Status: implemented

## Problem

用户希望继续在现有对话里说想法、回答追问和引用作品。

## Decision

回环 HTTP 只响应已验证的单份 HTML 作品，使用随机作品 ID，不提供控制功能、首页或导航。原会话负责解释不同方向并接收反馈。参见[独立试用页的取舍](../../rejected/feature/2026-12-12-brief-trial.md)。

## Alternatives considered

保留独立入口再推荐用户少用它，依然会留下第二条交互路径。纯静态截图不能验证真实操作。

## Consequences

每份原型能直接试用。链接属于当前本地运行，关闭后需要重新挂载才能再次打开。
