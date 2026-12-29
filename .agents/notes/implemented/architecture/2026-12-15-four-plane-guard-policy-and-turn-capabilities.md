# 四平面安全守卫策略真源、线程级沙箱凭证与合并属性预检

Status: implemented

## Decision

安全边界以 [guard-policy.json](../../../../guard-policy.json) 与 [guard_policy.py](../../../../contracts/policies/guard_policy.py) 为唯一策略管理点（PAP），将 [boxes/security_guard/](../../../../boxes/security_guard/) 收口为 PAP/PIP/PDP/PEP 四平面纯确定性裁决，全程零大模型风险猜测。完整策略矩阵与角色表见[安全守卫架构](../../../../docs/architecture/security-guard.md)。

运行器彻底退役 `danger-full-access`，按 `TurnSandboxRequest` 签发冻结 `TurnSandboxPolicy` 与独立 `turn_tmp` 并关闭外网。池级 macOS Seatbelt 按固定根锁死凭据与私有配置（即使 `codex_bin` 位于受管配置目录下也严禁剥离 `deny_roots`），非主控对 `.system_generated/logs` 等动态会话子路径的隔离交由宿主钩子与 RPC 的 `ProtectedPaths` 按路径段拦截，实现零池重启隔离。路径遍历同时核验词法与物理双路径以阻断软链折返与悬空链接写入；合并前在临时对象库预测并校验四棵树的 `filter` 与 `merge` 属性均可静态验证，且强制 `-c core.hooksPath=/dev/null` 防止外部仓 `<repo>/.gitattributes` 驱动器与钩子在非交互合并中执行任意命令。[沙箱策略](../../../../boxes/security_guard/sandbox.py) · [RPC 审批](../../../../boxes/security_guard/rpc_approval.py)

## Alternatives considered

- **继续使用 `danger-full-access` 仅靠事后 `git_fence` 兜底**：事后审计无法阻止回合中途读取凭据、篡改相邻工作树或写出仓外副作用；线程级 `TurnSandboxPolicy` 从执行期源头封堵越界。
- **在池级 Seatbelt 配置中动态枚举所有宿主会话子目录**：会话增减会迫使共享 `app-server` 频繁重启排空；固定池级拒绝根加路径段 `ProtectedPaths` 达成零重启隔离。
- **信任目标仓自定义 `.husky` 或 `<repo>/.gitattributes` 合并驱动器**：外部仓钩子与过滤器会在自动合并探针中执行不可控脚本并破坏免确认合并前提。
