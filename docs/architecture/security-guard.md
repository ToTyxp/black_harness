# 安全守卫与宿主授权

- Domain: security-guard
- Owns: `boxes/security_guard/`, `boxes/conductor/`, `assembly/runtime_hook.py`, `assembly/codex_hook.py`, `assembly/codex_project.py`, `assembly/confirmation.py`
- Contracts: `contracts/ports/guard_contract.py`, `contracts/policies/guard_policy.py`

## 1. 边界与职责

- `SecurityGuardPort` 独占凭据红线、宿主认证、槽 2 裁决、`git_fence`、沙箱签发与 RPC 审批。
- `conductor` 发布规程与模板，禁止 Python、代答或自行授权。审查范围由引擎信封确定。
- 两个宿主钩子只翻译事件与裁决。`codex_project.py` 校验注册，`confirmation.py` 对接 macOS 人工确认。

### 编排规程

- AGY 每回合加载 `GEMINI.md`，Codex 根会话加载 `CODEX.md`，负责规划、派工、续批与合入。队长按 `bbx-squad-lead.md` 拆片与回收委派。三处各定修复轮次。
- 副队长按 `bbx-deputy-lead.md` 交卷。确认、排障、MCP 与 CLI 对照、热池容量、异常恢复、队长派遣与 PR 摘要模板见 `WORKFLOWS.md`。
- 显式核验计划时加载 [bbx-plan-max](../../boxes/conductor/skills/bbx-plan-max/SKILL.md)（含 `plan_audit` 示例），整理仓库时查 `REPO_HYGIENE.md`。
- 规则、代理、提示词各三份，技能一份，共十份，受 [doc-budgets.json](../../doc-budgets.json) 约束。相对链接限插件内，项目路径按安装仓库解释。

## 2. 核心流与接缝

### 宿主事件

- Codex 在启用项目的主工作树核验快照和钩子对。`SessionStart` 仅向根会话注入[主控规程](../../boxes/conductor/prompts/CODEX.md)。`PreToolUse` 拒绝空或损坏载荷。
- `BranchBindingLookup` 从 OCC 获取 `child_wt`、保护范围、委派身份和活跃写集。恢复须核对实例，写入不得侵入活跃写集。
- `_auth.py` 扫描转录前 15 行，遇首个 `PLANNER_RESPONSE` 停止。AGY 子代理系统信封优先于同窗口普通 `USER_INPUT`。锁头支持引号与平衡嵌套方括号。

| 身份 | 权限边界 |
| --- | --- |
| `coordinator` | 只读切片，`--out` 同受限制。唤起 `bbx-squad-lead` 必须带合法锁头。 |
| `locked` | 队长受仓库、分支和保护范围约束。副队长还须匹配父支、委派 ID、代次和 `ACTIVE` 状态，禁止再委派、合并和送审。 |
| `subagent` | 无锁 AGY 子代理可读写常规文件，禁写切片或启动 BBX 编排代理。仅开放 `help`、`status` 与该角色独占的 `consult`（仓库和提示词文件只读）。 |
| `untrusted` | 坏锁、异常会话或身份不可证时禁止写入与执行。 |

- [确认清单](../../boxes/conductor/rules/WORKFLOWS.md)规定主控 `merge-main` 需 `force_ask`，`update-spec` 需 `ask`。允许 Shell 的角色嵌套超过 `limits.nested_shell_max_depth` 须确认。确认不扩权。

### 分支锁与命令

- `submit`、`update-spec` 和 `review` 核验锁头与快照保护并集。`submit` 和 `update-spec` 对内联 `edits` 预检 `scope.allowed` 与保护范围，含重命名双端。`wait`、`abort` 核验仓库和分支归属，无需重传保护范围。
- 祖先别名可定位检出。按序解析软链与 `..`，词法与物理路径均须满足委派、保留与保护范围，禁止越界折返或经悬空链接写入。
- 检出根整串匹配冻结门禁才授权运行器、环境前缀与子 Shell。逐段核验目录、重定向和 Git 写入。分段与变量绑定共用词法流，闭合的引号 Here-document 按数据处理，解释器输入除外。
- 分支 Git 写方括号路径须带 `--literal-pathspecs`，配置覆盖仅准 `-c core.hooksPath=/dev/null`。合并前用临时对象库预测，工作树、索引、传入树与合并树的 `filter`、`merge` 属性均须可验证。

### 回合授权

- 守卫按 `TurnSandboxRequest` 的角色、沙箱与路径签发冻结的 `TurnSandboxPolicy`。运行器启动与恢复线程均核验权限档案和 `approvalsReviewer="user"`。线程级 Seatbelt 与 RPC 共用凭证，禁联网、读凭据或扩权，RPC 禁 `jj` 与推送。
- 宿主 `preflight` 在独立 CoW 检出执行门禁，不受审查线程沙箱约束。守卫静态检查 `gate` 和 `verify_cmd`，审查线程只按冻结的 `scope.diff_range` 取证。

## 3. 状态与不变式

- `worker:readonly` 以仓外空目录 `.worker-cwd` 为 `cwd`，`repo` 仅标识仓库，主仓与受管检出均禁访。运行器关闭 `shell_tool`、`unified_exec`、`unified_exec_tty`、`shell_snapshot`、`multi_agent` 与 `multi_agent_v2`，`project_doc_max_bytes = 0`。工兵命令、文件变更与扩权 RPC 审批一律拒绝（`guard:rpc.worker_tools_denied`）。
- `exec:readonly` 全只读。可写回合限 `cwd` 与 `turn_tmp`（`TMPDIR`），工具链缓存在临时目录派生，确认停止才回收。`review:cow` 的 `.git` 只读、`.jj` 禁访，RPC 禁写 Git。仅 `exec:cow` 可在副本内写 Git。
- 池级 Seatbelt 按固定目录根禁访，不枚举会话目录。`codex_bin` 或目标落入拒绝根时配置失败。宿主与 RPC 的 `ProtectedPaths` 另按路径段检查非主控禁访序列（如 `.system_generated/logs`）。`grantRoot` 与显式写授权均核验受保护子路径。
- 工兵通过宿主信封接收计划和报告。队长、副队长与无锁子代理对 `brain` 工件默认只读，可读步骤回执。无锁 AGY 子代理仅在会话 ID 与非软链转录路径一致时可写自身 `brain/<cid>/scratch/**`。主控可读会话日志。
- `.git`、`.jj`、`.task-tmp` 禁作切片交付路径。提交钩子与审查预检共用 `path_rules`，保护模式先分词再对字面量做 NFD + casefold，禁写范围不释放并发占位。
- 本机确认只接受明确肯定答复，取消、超时或不可用均停止。

## 4. 策略与门禁归因

- PAP 为 [guard-policy.json](../../guard-policy.json) 与 [guard_policy.py](../../contracts/policies/guard_policy.py)，本地只可追加 `deny_roots`。PIP 提供身份、锁与 OCC 绑定，PDP 由守卫裁决，PEP 在钩子、Seatbelt 和 RPC 执行。按 `policy_id`、钩子 `rule` 与 RPC `denial_rules` 定位拒绝原因。
- `check_guard_ssot.py` 核对策略、沙箱设置和编排确认清单。契约测试见 [安全守卫](../../tests/contracts/test_security_guard.py)、[Codex 守卫](../../tests/contracts/test_codex_guard.py) 与 [编排规则](../../tests/contracts/test_conductor_and_observer.py)。
