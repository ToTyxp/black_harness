---
description: "非 BBX 宿主子代理被 PreToolUse 误判为 untrusted 时，查阅无锁会话的身份识别、四态权限边界与发布前冒烟测试。"
kind: "postmortem"
---
# 0005 · P1 全局 PreToolUse 钩子将非 BBX 宿主子代理误判为 untrusted

## Executive summary

全局安装的 `bbx-runtime` `PreToolUse` 钩子（`matcher: "*"`）拦截本机所有工作区与全部子代理调用，而在 Antigravity 中由 `/boost`（`DeepInvestigator` / `DeepCoder`）、`/swarm`、`research` 等启动的普通宿主子代理并无 `USER_INPUT` 记录，其会话日志以宿主投递的 `SYSTEM_MESSAGE`（`[Message] ... sender=<parent> ... content=<prompt>`）开场且不含 `[SUBAGENT_LOCK ...]`。根因在于 `boxes/security_guard/policy.py` 的 `_identity_from_input` 将所有匹配 `[Message] ... sender=` 却不带 `[SUBAGENT_LOCK ...]` 的子代理一刀切判为 `untrusted`，导致 `host_guard.py` 拒绝其全部文件编辑、`run_command` 与嵌套 `_SPAWN_TOOLS`（`invoke_subagent` / `define_subagent` / `manage_subagents` / `run_workflow`），直接打断跨仓库 `/boost` 嵌套子代理流水线与只读 `research` 探测。既有测试与发布冒烟未能拦下该缺陷，是因为原身份模型仅覆盖主控、带锁 BBX 队长/副队长与异常 `untrusted` 三态，未将无锁普通宿主子代理纳入契约矩阵，`publish-release.sh` 也未在切流前实跑 `PreToolUse` 冒烟。修复将认证扩展为四态（`coordinator` / `locked` / `subagent` / `untrusted`），在保留凭据/切片禁写、高危命令 `force_ask`、BBX 只读白名单 `host_subagent_bbx`（`help` / `status`）与主控启动 `bbx-squad-lead` 源头锁校验的前提下放行合法非 BBX 宿主子代理，并将真实 `transcript_full.jsonl` 回归与切流前 `PreToolUse` 冒烟纳入本地全量门禁。

## Guardrails

- 四态认证与角色守卫策略将合法无锁 `SYSTEM_MESSAGE` 子代理识别为 `subagent`（允许常规读写、壳命令、嵌套派发与 `host_subagent_bbx` 只读命令，禁止 BBX 写/编排命令与启动 BBX 代理），坏锁、空正文与损坏日志继续 fail-closed 为 `untrusted`，主控启动 `bbx-squad-lead` 须在源头携带合法锁头。[安全守卫策略](../../boxes/security_guard/policy.py)、[宿主守卫裁决](../../boxes/security_guard/host_guard.py)、[策略真源](../../guard-policy.json)
- 安全守卫契约测试独立覆盖四类角色对嵌套 `invoke_subagent`、`run_workflow`、常规壳命令、`~/.gemini/antigravity/brain/` 读写、凭据与切片禁写、高危命令 `force_ask`、BBX 读写命令及链式绕过、源头启锁校验的正反断言。[安全守卫契约测试](../../tests/suites.json#security-guard)
- 真实 `PreToolUse` 钩子总装测试直接以 `/boost`（含 `SYSTEM_SDK` 周期提醒与 `[Message]`）与 `research`（含 `SessionStart` 注入与 `[Message]`）的真实 `transcript_full.jsonl` 载荷驱动 `runtime_hook.py` 验证放行与拦截边界。[钩子与观测总装测试](../../tests/suites.json#assembly-mcp-and-hooks)
- 发布脚本切流冒烟在每次 `publish` 上线前对已安装 `runtime_hook.py` 实跑 `PreToolUse` 冒烟（验证空输入拒绝、`/boost` 嵌套 `invoke_subagent` 与壳命令放行、BBX 写操作与坏锁拒绝），阻断同类误拦带病切流。[发布切流脚本](../../scripts/publish-release.sh)
