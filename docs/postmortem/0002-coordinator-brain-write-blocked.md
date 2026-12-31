---
description: "主控写入宿主 brain 计划工件被拒时，查阅工兵只读规则误用于主控的原因与分角色权限测试。"
kind: "postmortem"
---
# 0002 · P1 主控写入宿主 brain 工件被安全守卫误拦

## Executive summary

发布 `edd3bb6` 后，其他运行会话中的 Antigravity 主控在写入自身宿主计划工件 `~/.gemini/antigravity/brain/<cid>/implementation_plan.md` 时立即被 `PreToolUse` 钩子拒绝。根因在于 `boxes/security_guard/policy.py` 的 `ProtectedPaths.for_host(..., coordinator=True)` 把本仅用于限制 Codex 工兵与受限子代理的 `WORKER_READONLY_ROOTS`（`~/.gemini/antigravity/brain`）无条件赋给了主控实例的 `readonly_roots`，导致所有写文件与补丁工具触及宿主工件目录时触发只读路径拦截。既有测试未能拦下该缺陷，是因为 [安全守卫契约测试](../../tests/suites.json#security-guard)当时把主控身份与受限子代理（`[SUBAGENT_LOCK]`）混写在同一断言循环内，错误地将主控写 `~/.gemini/antigravity/brain/` 固化为期望 `deny`，而装配冒烟测试也未覆盖主控写计划工件的场景。修复将 `WORKER_READONLY_ROOTS` 严格限定于非主控会话，并在契约测试中拆开主控与非主控角色的正反断言。

## Guardrails

- `ProtectedPaths.for_host` 在 `coordinator=True` 时仅携带凭据与 Codex 敏感路径拒绝集，不再挂载 `WORKER_READONLY_ROOTS`；仅非主控会话对 `~/.gemini/antigravity/brain/` 施加只读约束。[安全守卫策略](../../boxes/security_guard/policy.py)
- 安全守卫契约测试分别断言主控调用 `write_file`、`edit_file` 与 `bbx exec --out` 写入 `~/.gemini/antigravity/brain/` 返回 `allow`，同时受限子代理写文件、打补丁、壳重定向以及工兵 RPC 写入该目录仍返回 `deny`。[安全守卫契约测试](../../tests/suites.json#security-guard)
