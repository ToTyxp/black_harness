# Agent Note: 以独立 ACP 会话复用 agy 进程

Status: implemented

## Problem

连续试用和改口要求低启动时间，同时不能把上轮的临时思路传给新作品。

## Decision

每个执行器持有独立常驻 agy 进程和临时空工作目录，单请求单会话，拒绝权限和工具。通过 start、run、close 及 AbortSignal 操作。见[实测](../../../../docs/iterations/agy-transport.md)。

## Alternatives considered

每次启动 agy 重付握手时间。沿用一条对话会把尝试历史耦合进新题。

## Consequences

降低交接等待。传入模型须存在，取消确认失败则关闭进程并明确上报。
