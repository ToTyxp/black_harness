# 代际令牌归属

Status: implemented

## Decision

写入者每次发布使用唯一令牌。持锁确认当前令牌仍归自己后才可回滚，禁止覆盖后来者。所有写入入口共用此约束。

## Alternatives considered

仅比较值无法识别两次同值发布。无条件恢复旧值会覆盖其他写入者的成功结果。
