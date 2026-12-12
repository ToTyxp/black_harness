# Agent Note: 常驻 Codex App Server 按题隔离线程

Status: implemented

## Problem

短试用需要在用户改口后立即接新题，原型不该接触其他题的上下文。

## Decision

执行器在 start 时握手和开首线程，run 复用进程并按题新开临时线程。权限与工具事件不能放行，终止见[传输记录](../../../../docs/iterations/codex-transport.md)。

## Alternatives considered

每次执行 codex exec 无法复用热进程，同一对话续问会携带上轮语境。

## Consequences

保留基础会话成本。目录可见不保证请求可达，调用失败计入实际样本。
