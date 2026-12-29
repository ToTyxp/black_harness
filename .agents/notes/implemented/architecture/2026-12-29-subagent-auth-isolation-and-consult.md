# 四态宿主认证矩阵、无锁子代理咨询与编排子代理组件剥离

Status: implemented

## Decision

[boxes/security_guard/_auth.py](../../../../boxes/security_guard/_auth.py) 将宿主会话身份收敛为 `coordinator`、`locked`、`subagent`、`untrusted` 四态矩阵，闭合将正常宿主子代理误拦为 `untrusted` 的缺陷（[0005 复盘](../../../../docs/postmortem/0005-host-subagent-blocked-as-untrusted.md)）。双宿主子会话认证采用最小交集契约与源头闭合优先级：[guard_contract.py](../../../../contracts/ports/guard_contract.py) 仅新增精确布尔字段 `HostToolRequest.subagent: bool = False`，[runtime_hook.py](../../../../assembly/runtime_hook.py) 与 [codex_hook.py](../../../../assembly/codex_hook.py) 在边界将子会话信号译为该布尔值（空串或半残载荷一律 `HOOK_FAIL_CLOSED`）；分类时系统信封、伪造锁头与损坏转录仍最先判 `untrusted`，合法 `[SUBAGENT_LOCK]` 仍判 `locked`，而 `subagent=True` 且首条输入为无锁普通 `USER_INPUT` 时直接定性为 `SessionIdentity("subagent")`，全程物理不构造 `coordinator`。[安全守卫架构](../../../../docs/architecture/security-guard.md)

无锁宿主子代理在 [guard-policy.json](../../../../guard-policy.json) 的 `host_roles.host_subagent_bbx` 下除 `help`、`status` 外仅开放四输入只读入口 `consult`（MCP: `bbx_consult`），物理封禁可写沙箱、工兵派发与编排代理唤起。四份编排子代理（[bbx-squad-lead.md](../../../../boxes/conductor/agents/bbx-squad-lead.md)、[bbx-deputy-lead.md](../../../../boxes/conductor/agents/bbx-deputy-lead.md)、[bbx-relay.md](../../../../boxes/conductor/agents/bbx-relay.md) 与 [bbx-scout.md](../../../../boxes/conductor/agents/bbx-scout.md)）全面启用 `excludeDefaultComponents: true` 物理剥离主控常驻规则与无关工具注入：`bbx-relay.md` 不写死 `model:` 也不注入 `--effort low` 以保住 `--tier inherit` 与队长推理强度；`bbx-scout.md` 锁定 `tools: [read_file, send_message]` 并硬锁仅准读取调用方显式列出的绝对路径，对未列出引用只报告不自扩读。清单与 Frontmatter 由 [check_guard_ssot.py](../../../../scripts/checks/check_guard_ssot.py) 内纯标准库实现的 `check_plugin_manifests` 在事前门禁硬检（对缺少邻近默认文件的最小测试夹具保持解耦容错）。

## Alternatives considered

- **先构造 `coordinator` 再按 `subagent=True` 事后降级，或让 `subagent=True` 短路全部转录检查**：前者违背源头闭合原则易在新增分支漏降级，后者会把携带合法锁头的队长误降为 `subagent` 或放行损坏转录。
- **向无锁宿主子代理开放完整 `bbx_exec` 并靠参数拦截 `--sandbox cow`**：宽参数面暴露写盘路径与会话续接标志，易成受限子代理逃逸口；专设四输入只读 `consult` 从接口形态锁死最小权限。
- **允许 `bbx-scout.md` 自行拼接并顺藤读取文中新发现的相对路径**：自扩读会让受控定界只读扇出退化为不可控多跳漫游，破坏读取范围与令牌预算确定性。
- **在 `scripts/publish-release.sh` 中调用外部宿主二进制校验插件清单并在缺失时静默跳过**：依赖外部二进制加静默跳过违反单轨无回退原则，也无法在离线 `verify_cmd` 中阻断坏 Frontmatter 合入。
- **在 `bbx-relay.md` 写死轻量 `model:` 或传 `--effort low`**：中继会话是 Codex 唤起 AGY 队长的入口，写死低配会覆盖 `--tier inherit` 与队长推理质量。
