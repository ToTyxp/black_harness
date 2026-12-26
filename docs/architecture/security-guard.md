# 安全守卫与宿主授权

- Domain: security-guard
- Owns: `boxes/security_guard/`, `boxes/conductor/`, `assembly/runtime_hook.py`, `assembly/codex_hook.py`, `assembly/codex_project.py`, `assembly/confirmation.py`
- Contracts: `contracts/ports/guard_contract.py`, `contracts/policies/guard_policy.py`

## 1. 边界与职责

- `security_guard` 通过 `SecurityGuardPort` 独占凭据红线、宿主认证、槽 2 裁决、`git_fence`、回合沙箱签发与 RPC 审批，不管账本、代理选路或租约存储。
- `conductor` 发布主控规则、队长规程、计划核验技能与审查模板，禁止 Python、自动代答和自行授予权限。审查范围由引擎通过信封确定。
- `runtime_hook.py` 与 `codex_hook.py` 翻译宿主事件和裁决。`codex_project.py` 定义项目钩子与注册校验，`confirmation.py` 对接 macOS 人工确认，均不另立策略。

### 编排规则的加载与归属

- AGY 每回合加载 `GEMINI.md`，Codex 根会话加载 `CODEX.md`。两者负责规划、派工、续批与合入裁决。分支队长独立加载 `bbx-squad-lead.md`，独占四步拆片与委派回收流程。仅这三个决策入口声明各自的修复轮次限制。
- 副队长按 `bbx-deputy-lead.md` 在授权内交卷。按需查阅的 `WORKFLOWS.md` 统一维护确认清单、守卫排障、MCP 与 CLI 对照、热池容量、异常恢复、队长派遣命令和 PR 审阅摘要模板。
- 仅显式核验计划时加载 `bbx-plan-max` 的 `SKILL.md`，由它维护 `plan_audit` 模型示例。仓库整理按需加载 `REPO_HYGIENE.md`。
- 十份插件文稿受 [doc-budgets.json](../../doc-budgets.json) 约束。插件独立发布，所有相对链接必须解析到 `boxes/conductor/` 内的现有目标。命令中的项目路径按安装仓库解释。

## 2. 核心流与接缝

### 宿主事件

- Codex 只在启用项目的主工作树核验当前快照和成对注册的钩子。`SessionStart` 只向根会话注入[主控规程](../../boxes/conductor/prompts/CODEX.md)。`PreToolUse` 将工具、参数、目录和会话交给守卫，空输入或损坏载荷按拒绝处理。
- 守卫通过 `BranchBindingLookup` 查询 OCC。`BranchWorktreeStatus` 提供 `child_wt`、分支保护、委派身份及活跃委派与工兵写范围。派工、恢复和写子树取锁与快照保护并集，恢复核对实例，禁止侵入活跃写集。
- AGY 按 `guard_contract.py` 中的 `AuthKind` 区分下列身份，不能把缺少认证证据当作主控授权。

| 身份 | 权限边界 |
| --- | --- |
| `coordinator` | 只读切片，`--out` 同受限制。唤起 `bbx-squad-lead` 必须带合法锁头。 |
| `locked` | 队长受仓库、分支和保护范围约束。副队长还须匹配父支、委派 ID、代次和 `ACTIVE` 状态，禁止再委派、合并和送审。 |
| `subagent` | 合法无锁宿主子代理可读写常规文件与工件、执行非高危命令、嵌套派发非 BBX 子代理。BBX 只开放 `host_subagent_bbx` 只读命令，禁止访问凭据、写切片或启动 BBX 编排代理。 |
| `untrusted` | 坏锁、异常会话或身份不可证时禁止写入与执行。 |

- 按[确认清单](../../boxes/conductor/rules/WORKFLOWS.md)，主控与宿主子代理触发 `merge-main` 等高危命令走 `force_ask`，主控 `update-spec` 走 `ask`。Shell 嵌套超过 `limits.nested_shell_max_depth` 时工兵禁用，其他角色须确认。确认不扩展角色权限。

### 回合授权

- 守卫按 `TurnSandboxRequest` 的角色、沙箱与路径签发冻结的 `TurnSandboxPolicy`。运行器启动与恢复线程均核验权限档案和 `approvalsReviewer="user"`。线程级 Seatbelt 与 RPC 共用凭证，禁联网、读凭据或扩权，RPC 禁 `jj` 与推送。
- 宿主 `preflight` 在独立 CoW 检出执行门禁，不受审查线程沙箱约束。守卫静态检查 `gate` 和 `verify_cmd`，审查线程只按冻结的 `scope.diff_range` 取证。

## 3. 状态与不变式

- `exec:readonly` 全只读。可写回合限 `cwd` 和独立 `turn_tmp`（`TMPDIR`），确认停止才回收。`worker:worktree`（含 `branch_jj`）与 `review:cow` 的 `.git` 只读、`.jj` 禁访，RPC 禁写 Git。仅 `exec:cow` 可在副本内写 Git。
- 工兵与受限子代理只读 `brain/<cid>` 中明确引用的工件。`paths.non_coordinator_denied_subpaths` 拒绝非主控访问含连续路径段 `.system_generated/logs` 的路径。主控可读会话日志，队长与副队长可读自身 `.system_generated/steps` 截断回执。池级 Seatbelt 不枚举会话目录。
- `.git`、`.jj`、`.task-tmp` 禁作切片交付路径。提交钩子与审查预检共用 `path_rules`，保护模式先分词再对字面量做 NFD + casefold，禁写范围不释放并发占位。
- 本机确认仅接受明确的肯定答复，取消、超时或确认器不可用均停止。禁止借换入口绕过确认。

## 4. 策略与门禁归因

- PAP 为 [guard-policy.json](../../guard-policy.json) 与 [guard_policy.py](../../contracts/policies/guard_policy.py)，本地只可追加 `deny_roots`。PIP 提供身份、锁与 OCC 绑定，PDP 由守卫裁决，PEP 在钩子、Seatbelt 和 RPC 执行。按 `policy_id`、钩子 `rule` 与 RPC `denial_rules` 定位拒绝原因。
- `check_guard_ssot.py` 核对策略、沙箱设置和编排确认清单。契约测试见 [安全守卫](../../tests/contracts/test_security_guard.py)、[Codex 守卫](../../tests/contracts/test_codex_guard.py) 与 [编排规则](../../tests/contracts/test_conductor_and_observer.py)。
