# 安全守卫威胁模型、角色权限分界与双态钩子裁决

Status: archived

归档说明：文中基于同步 work、可写切片克隆自跑 Git 写命令、WORKER_READONLY_ROOTS 常量及回合免外层 Seatbelt 的早期守卫实现已被 guard-policy.json 四平面策略、池级 Seatbelt + TurnSandboxPolicy 与四态宿主认证矩阵取代，现行设计见 docs/architecture/security-guard.md。

## Decision

[安全守卫](../../../../boxes/security_guard/policy.py) 的威胁模型明确锁定为**防止 AI 误操作与偷懒（prevent AI slips and laziness）**，而非防御恶意黑客提权越狱，死守四条底线：不脏主仓 `main`、不碰凭据与外部不可逆动作、多切片不互踩且禁交超 `2 MiB` 大文件、强制实跑冻结 `verify_cmd`。

按该威胁模型执行分层防护：`work` 与 `cow` 依靠独立隔离克隆、`git_fence` 与 RPC 审批约束写操作，不叠会触发 macOS Seatbelt 嵌套约束的外层沙盒；直接运行在主仓的 `readonly` 模式保留内核 `bbx_readonly`，并移除 [command_policy.py](../../../../boxes/security_guard/command_policy.py) 中僵硬的 12 命令白名单，改为拦截明显写/删/重定向/高危与凭据访问以放行 `find`、`jq`、`python3` 等只读分析工具。

路径边界精细切分且严格区分信任角色：`~/.netrc` 等凭据路径与 Antigravity 私有状态项枚举一律拒绝；`~/.gemini/antigravity/brain/` 仅在非主控会话（Codex 工兵与受限子代理）中挂载为 `WORKER_READONLY_ROOTS` 实施只读保护，主控保留自身计划与临时工件的读写权限。

宿主钩子 [host_guard.py](../../../../boxes/security_guard/host_guard.py) 与 [runtime_hook.py](../../../../assembly/runtime_hook.py) 复用 `normalize_host_mcp_tool` 统一识别 `call_mcp_tool`（lazy）与 eager 直调两种 MCP 载荷。在 `PreToolUse` 中，`update-spec` 返回宿主 `ask`，由宿主按用户审批设置裁决。`merge-main`（CLI 与 MCP），以及主控执行 `git merge`、`git rebase`、`git reset` 等原生合并或破坏性 Git 命令、`git push`、`gc --apply` 或发布脚本时，钩子均返回 `force_ask`，须由用户逐次确认。钩子在 `PostToolUse` 见非空 `error` 时严格判失败绝不写入合并指针。

嵌套 Shell（如 `sh -c`）逐层检查，前三层沿用内层命令的裁决。遇到第四层时，守卫对主控返回 `force_ask`，对工兵返回 `deny`。可写的切片克隆与 `cow` 副本允许工兵自行执行 `git reset`、`git restore` 或 `git commit --amend`。工兵执行 `git push` 一律返回 `deny`，只读工兵的 Git 写操作同样返回 `deny`。

## Alternatives considered

- 继续整目录封死 `~/.gemini/antigravity` 并由 CLI 复制会话副本进 `.task-tmp/`：虽能隔离其他会话目录，但多出一层拷贝胶水且违背“防手滑非防黑客”的极简威胁模型，故改为拆出私有状态项枚举并放开 `~/.gemini/antigravity/brain/` 供非主控零拷贝只读。
- 在 `readonly` 模式继续维护硬编码命令白名单：不断误杀分析日志与计划所需的 `jq`、`python3` 等常规工具，且内核 `bbx_readonly` 已兜住主仓禁写，故改为显式禁写与凭据拦截。
- 将 `WORKER_READONLY_ROOTS` 无条件挂给所有宿主会话：在上线实测中导致主控写入自身宿主计划工件被拦截（详见 [0002 复盘](../../../../docs/postmortem/0002-coordinator-brain-write-blocked.md)），故按主控与非主控角色物理隔离策略并在契约测试中分角色独立断言。
