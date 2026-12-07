# verify_cmd 全源静态校验与不恢复 OS 级 Seatbelt 写沙箱

Status: implemented

## Decision

BBX 采用「安全守卫防止 AI 误操作和偷懒（prevent AI slips and laziness）」的唯一威胁模型，对所有来源的 `verify_cmd`（包括通过 `--slices-file` 加载的切片内嵌验测命令）在 [bbx_cli.py](../../../../assembly/bbx_cli.py) 解析完最终切片列表后，统一调用 [security_guard](../../../../boxes/security_guard/host_guard.py) 的 `validate_verify_command` 执行同源静态检查，批次默认值与切片命令共用同一套规则。

[worktree_occ/_verify.py](../../../../boxes/worktree_occ/_verify.py) 的 `/bin/sh` 验测和 `bbx exec --sandbox cow` 的 Codex 可写回合均在隔离副本运行，不嵌套 OS 级 Seatbelt 写沙箱。执行边界由受控环境、静态命令校验、`git_fence` 与主干干净检查共同约束。

## Alternatives considered

- **在 `_verify.py` 与 CoW 审查进程启动处恢复 macOS Seatbelt 写隔离沙箱**：内核沙箱能阻断脚本通过绝对路径写回宿主，但在已有宿主沙箱的 macOS 环境中嵌套 Seatbelt 会导致死锁、`Operation not permitted` 和工具链缓存写入失败。主仓意外变脏时由 `git status` 与 `merge-main` 干净检查发现。
- **只检查内联命令而跳过 `--slices-file` 内嵌 `verify_cmd`**：会导致内联 `--verify-cmd` 与 `--slices-file` 出现安全校验双标准，补齐同源静态检查仅需极薄调用且零兼容性副作用，故必须补齐。
