# Agent Note: 按可操作原型交付时间选择模型

Status: implemented

## Problem

热会话和首字速度不能衡量用户能多快开始试用。

## Decision

固定短题，分 CLI 选择通过交互检查后中位数最低的复测候选，决策配置位于 experiments/settings.mjs。参见[首批对照](../../../../docs/iterations/2026-12-12-01-models.md)。

## Alternatives considered

按名称猜测性能没有账户侧证据。只测输出速度会遗漏推理和等待。

## Consequences

样本小，速度会随题目、服务和本机负载波动。完整交付仍需跨题复测。
