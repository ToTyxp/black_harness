# 收敛至最薄安全边界以消除沙盒嵌套死锁

Status: archived

归档说明：文中 worktree 与 cow 模式使用 danger-full-access 的早期过渡设计已被 guard-policy.json 四平面策略、线程级 TurnSandboxPolicy 及 worker:readonly 纯 Git 候选模式取代，现行设计见 docs/architecture/security-guard.md 与 .agents/notes/implemented/architecture/2026-12-28-f3-pure-git-cutover-and-ondemand-context.md。

## Decision

BBX V10 将工兵执行与冻结验测收敛为最薄物理安全边界，优先保障「随时可跑」而非在应用层与子进程层叠套不可嵌套的沙盒。主干保留三条物理底线：独立切片克隆与一次性临时验测副本隔离主仓工作树、`git_fence` 与 `scope` 审计及宿主对 `merge-main` 与 `git push` 的 `force_ask` 守住不可逆入口、以及凭据目录与三态会话认证红线。在此基础上进行三处减法：`boxes/worktree_occ/_verify.py` 移除强制 Seatbelt 外壳，直接在一次性解压且无 `.git` 的临时检出目录内以隔离 `HOME`/`TMPDIR` 运行 `verify_cmd`；`boxes/codex_runner/turn.py` 与 `boxes/codex_runner/home.py` 在 `worktree` 与 `cow` 模式下改用 `danger-full-access` 并移除未使用的 `bbx_workspace` 配置，仅在直接操作主仓的 `readonly` 模式保留 `bbx_readonly`；`boxes/security_guard/command_policy.py` 移除非只读工兵的壳词法不透明命令拦截（放行 `sh -c`、`python -m`、`node`、环境变量前缀、通配符与常规重定向），仅保留凭据路径、高危确认命令、工兵内调 `bbx`、越界删除与 `readonly` 禁写检查。

## Alternatives considered

- **在 `_verify.py` 保留 Seatbelt 并仅放宽检出目录写权限与本地回环**：无法解决 macOS Seatbelt 内核禁止嵌套的物理约束，在已处于外层沙盒的宿主或测试调用 `sandbox-exec` 时仍会报 `SEATBELT_UNAVAILABLE` 而阻断运行，故否决。
- **将冻结验测迁移至常驻守护进程代跑以绕开外层沙盒**：在 `boxes/worktree_occ/` 与 `boxes/codex_runner/` 之间引入新的跨盒进程通信与故障面，违背黑盒解耦与极简底座原则，故否决。
- **同时移除 `readonly` 模式的 `bbx_readonly` 保护**：`bbx exec --sandbox readonly` 直接运行在用户主仓而非独立克隆，保留 `bbx_readonly` 对 `bbx run` 零影响且能兜住主仓只读边界，故暂不移除。
