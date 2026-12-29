# 分支队长与工兵职责划界及编排复杂度选模

Status: archived

归档说明：文中基于 agy_session_dir 工兵自读会话目录、bbx_work 同步派工与队长调 bbx_exec CoW 审查的早期流程已退役；按编排复杂度选择 flash/inherit 与子代理隔离规程现由 .agents/notes/implemented/architecture/2026-12-21-conductor-rule-ownership-and-budgets.md 与 docs/architecture/security-guard.md 承接。

## Decision

BBX V10 在编排规程与工兵指令两侧同步划清分支队长与 Codex 工兵的职责边界。[_rounds.py](../../../../boxes/worktree_occ/_rounds.py) 统一工兵内置指令与 `agy_session_dir` 说明，明确存在 `agy_session_dir` 时由工兵先只读查阅主控计划工件，再结合仓内 `context_refs` 独立完成源码阅读、实现设计与聚焦验测。

[bbx-squad-lead.md](../../../../boxes/conductor/agents/bbx-squad-lead.md) 将队长职责收敛为拆片派工、异常恢复、薄接线与收口审查，并确立四条规程红线：主控已附详案时仅读计划与最多一次目录或入口核对即派工，禁止通读待改实现正文、全量单测与历史提交；`intent` 指针化引用主控计划路径与核心验收红线，禁止重抄详设或代推算法；批次合流后仅核对回执与变更统计，禁止逐行重读子工作树源码，统一交独立 `bbx_exec` CoW 副本集中审查；常规单波次派工按需读取 `bbx_work` 与 `bbx_exec` 契约，非恢复场景不预读整本手册、未用工具契约或空跑 `bbx_status`。同时，[GEMINI.md](../../../../boxes/conductor/rules/GEMINI.md)、[WORKFLOWS.md](../../../../boxes/conductor/rules/WORKFLOWS.md) 与 [SKILL.md](../../../../boxes/conductor/skills/bbx-plan-max/SKILL.md) 统一改为按编排复杂度选模：主控已给详案的单波次或清晰并行分支无论底层代码复杂度均选 `flash`，仅无详案、多波次依赖演进或复杂跨片薄接线恢复时选 `inherit`。跨工作树执行普通 Shell 或 Git 命令时由 [host_guard.py](../../../../boxes/security_guard/host_guard.py) 提供经 `shlex.quote` 转义的切目录指路并区分 BBX CLI 直接调用例外。上述约束由 [test_conductor_and_observer.py](../../../../tests/contracts/test_conductor_and_observer.py) 与 [test_security_guard.py](../../../../tests/contracts/test_security_guard.py) 守卫。

## Alternatives considered

- **为分支队长单独设定 `medium` 思考强度**：Antigravity 宿主 `invoke_subagent` 仅暴露离散的 `Model` 档位枚举，自定义代理 Frontmatter 不支持独立配置思考强度，无法在继承高思考主控时单独下调子代理思考深度；改为按编排复杂度选择 `flash` 与 `inherit`，把重度实现推理留在 Codex 工兵与 CoW 审查。
- **在 `PreToolUse` 钩子中硬限制队长 `read_file` 次数或在 `bbx_work` 硬拒绝超长 `intent`**：跨回合读盘计数需引入隐形钩子状态机且易在恢复与薄接线时误杀，字数硬截断会误伤无详案的自然语言派工并诱发额外重写回合，违背减法与无状态机原则。
- **在 [bbx-squad-lead.md](../../../../boxes/conductor/agents/bbx-squad-lead.md) 内嵌工具参数速查表**：参数副本会与 [cli_contract.py](../../../../contracts/cli/cli_contract.py) 及 [WORKFLOWS.md](../../../../boxes/conductor/rules/WORKFLOWS.md) 形成双真值源，改为声明常规流程按需读取所需工具契约。
- **允许队长合流后手工抽检 `child_wt` 源码再进 CoW 审查**：人工抽检与独立 CoW 实证审查职责重叠且易滑回通读源码，改为将防作弊红线写入 CoW 审查清单由独立审查者一次兜底。
