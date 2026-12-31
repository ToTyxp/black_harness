# 同值并发回滚测试

Status: implemented

## Decision

回归套件固定覆盖两个写入者先后发布同值、后者成功而前者持久化失败的交错顺序。断言检查后者令牌及值均保持不变。该用例持续保护[代际令牌归属](../architecture/2026-01-07-generation-ownership.md)。

## Plan

下一轮将增加同值并发发布的用例，并核对后者令牌和最终值。

## Alternatives considered

只断言最终值会漏掉令牌被旧写入者恢复的错误。
