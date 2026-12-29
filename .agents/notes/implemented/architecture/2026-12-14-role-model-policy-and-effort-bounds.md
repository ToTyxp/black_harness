# 顶层模型策略单一真源与按角色推理强度边界

Status: implemented

## Decision

全仓模型选择、推理档位、角色默认、服务档位、并发水位与超时统一上提至顶层 [model-policy.json](../../../../model-policy.json)，由 [model_policy.py](../../../../contracts/policies/model_policy.py) 唯一校验，严禁业务模块散落硬编码兜底默认值，并由 [check_model_policy.py](../../../../scripts/checks/check_model_policy.py) 与 [check_hardcoding_ssot.py](../../../../scripts/checks/check_hardcoding_ssot.py) 在事前门禁硬检。

推理强度按角色非对称封顶：全局保留五档供审查、探路、咨询与计划审计选用（其中 `roles.review.effort` 默认 `high`，`roles.plan_audit` 默认 `gpt-6.3-astra` 与 `xhigh`）；工兵受 `worker_max_effort: "high"` 硬上限约束，默认注入 `medium` 且自动升档止于 `high`。本仓实盘遥测显示 `high` 档工兵回合均值耗时约为 `medium` 档的 `2.05` 倍，禁止工兵盲目继承宿主 `xhigh`/`max` 可在不损局部实现质量的前提下削平长尾延迟与令牌消耗。

## Alternatives considered

- **允许工兵默认继承外层宿主会话的 `xhigh` 或 `max` 档位**：局部编码切片契约已收窄，透传高档推理会普遍触发数倍解码耗时膨胀与超时风险。
- **所有角色共用单一全局默认推理强度**：统一 `medium` 削弱树干跨支接缝审查深度，统一 `high` 以上则拖慢常规切片吞吐。
- **在 `boxes/codex_runner/` 与 `boxes/worktree_occ/` 内各自维护角色默认字典**：双处维护曾多次引发预检、升档与外层 MCP 超时推导口径漂移。
