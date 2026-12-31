# 仅按值回滚

Status: rejected

## Decision

多次评审都有人建议省去令牌，只在当前值等于失败写入值时回滚。不同写入者可发布相同值，比较值会把后者的成功写入误判为自己的写入。只有存储层能证明整个发布与回滚窗口内写入者独占时才可重议。

## Alternatives considered

保留[唯一令牌](../../implemented/architecture/2026-01-07-generation-ownership.md)能区分同值写入。增加值的摘要仍无法区分同值写入者。
