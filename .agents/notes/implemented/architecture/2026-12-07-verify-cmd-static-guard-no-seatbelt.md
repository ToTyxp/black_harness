# verify_cmd 全源静态校验与宿主隔离验测免嵌套 Seatbelt

Status: implemented

## Decision

BBX 对所有来源的冻结门禁与验测命令（包括 `branch --gate` 及 `submit` / `update-spec` 的批次与切片级 `verify_cmd`）统一调用 `SecurityGuardPort.validate_verify_command` 执行同源确定性静态检查，批次默认门禁与切片内嵌命令共用同一套词法与路径规则。[安全守卫架构](../../../../docs/architecture/security-guard.md)

[worktree_occ/_verify.py](../../../../boxes/worktree_occ/_verify.py) 的宿主 `/bin/sh` 隔离验测与审查前置 `preflight` 门禁在独立临时检出副本中运行，不叠套外层 macOS Seatbelt 写沙箱以避免宿主环境下的内核沙箱嵌套冲突；为适配依赖 `.git` 发现工程根的 Go、Rust、TypeScript 等异构外部仓，检出提供仅含候选提交、树对象与工作文件的单提交私有锚定 `.git` 视图（无远端、无完整历史、无 alternates），结束后复核跟踪文件、索引与引用零篡改，且仅在成功日志显式报告零测试且无任何真实执行证据时才判空测。Codex 模型回合则由池级 Seatbelt 与线程级 `TurnSandboxPolicy` 独立约束，执行边界与静态命令校验、`git_fence` 及工作树洁净复核正交闭合。

## Alternatives considered

- **在 `_verify.py` 宿主验测子进程外再嵌套一层 macOS Seatbelt 写隔离沙箱**：内核沙箱虽能阻断脚本通过绝对路径写回宿主，但在已处于外层沙箱的 macOS 宿主或测试环境中嵌套 `sandbox-exec` 会触发内核拒绝与工具链缓存写入失败；单提交私有锚定检出配合隔离环境变量与跟踪树洁净复核即可守住验测边界。
- **在完全无 `.git` 的裸解压树中运行外部仓 `verify_cmd`，或直接暴露真实主仓 `.git`**：前者会在 Go、Rust 与前端工具链中频繁触发误报失败，后者会破坏隔离边界并泄露完整历史；单提交私有锚定 `.git` 兼顾工具链兼容与历史零泄露。
- **只检查顶层门禁参数而跳过切片列表内嵌的 `verify_cmd`**：会导致批次默认门禁与切片自定义 `verify_cmd` 出现安全校验双标准，统一收口同源静态检查零兼容性负担且消除旁路。
