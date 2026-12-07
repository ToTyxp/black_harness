---
name: bbx-plan-max
description: >-
  当用户输入 /bbx-plan-max，或在 /plan 模式明确要求 Astra 核验计划时激活。按用户指定或主控自适应选定的档位做一次只读双栏评审。
---

# BBX Astra 单发计划核验（`/bbx-plan-max`）

仅在用户显式触发时执行一次只读核验。禁止自动多轮追 `PASS`。

用户显式指定 `low`、`medium`、`high`、`xhigh` 或 `max` 时按该档执行。未指定时，主控按模块规模、跨模块耦合度与风险面自动选档。启动时用一句话告知所选档位及原因，无需追问。

- `low` 用于边界清晰的单文件、文档或配置微改。
- `medium` 用于契约稳定的常规模块开发。
- `high` 用于跨模块并行切片、公开接口或状态结构演进。
- `xhigh` 用于高风险并发锁竞态、沙箱隔离、底层协议或核心算法重构。
- `max` 用于极端全域重构。

立方案前优先做减法，判断删减冗余或收敛边界能否解决问题。用 `bbx_exec` 传 `sandbox='readonly'`、选定的 `effort` 和当前会话的 `agy_session`，按触发方式准备核验输入。

## 两种核验场景

- **场景 A · 全案核验**（用户仅输入 `/bbx-plan-max`）：确保计划开头已用自然语言写清已锁定的核心目标、功能边界与减法/非主流取舍，随计划一并传入，防止核验按常规先验将既定方案拉回仅修补现状。
- **场景 B · 定向焦点核验**（用户附带审阅重点或约束，如「只审工作树隔离方案」「只审工程化实现，不调整既定决策」「重点审扩展性与 AI 便利性」）：
  1. **聚焦封装输入**：在 `scratch/` 组装核验输入时，于文档最顶部显式置顶两段前置指令——**「本次审阅焦点」**（逐条转述用户指定的待审模块或维度）与**「锁定不调整范围」**（明确标出用户不让动的决策与其他章节），其后再附完整计划作为只读背景上下文（防断章取义，但严禁评审发散改写非焦点部分）；
  2. **按焦点收敛档位与吸收范围**：自适应选档仅按焦点所涉复杂度定档；核验返回后，只自动吸收与焦点直接相关的工程可行性硬伤，严禁因焦点外建议改动原计划其他章节或已锁定决策。

```text
~/.gemini/config/plugins/bbx-runtime/bin/bbx exec <repo> --sandbox readonly --agy-session <cid> --instructions <conductor_prompts>/PLAN_AUDIT_PROMPT.md --prompt <plan> --out <out> --effort <level>
```

设置 `BBX_RUNTIME_BIN` 时用该变量所指的可执行文件替换示例入口。`<conductor_prompts>` 指向已安装的 `bbx-conductor/prompts/`。用户指定模型时传 `--model <model>`。

## 核验结果吸收与干净定稿

- **守住目标与焦点边界**：🔴 `feasibility_gaps` 仅自动吸收符合本次核验范围的工程可行性硬伤；若某条建议触动原定目标、核心功能、已锁定决策或超出用户指定的审阅焦点，一律升格为待拍板项交用户决定，严禁静默缩水计划或丢弃原方案模块。
- **核验摘要留聊天，计划文档保终稿纯度**：核验查出的硬伤与修订说明一律写在**聊天正文**；计划工件必须按原定目标、完整模块与章节结构内化吸收，始终是一份干净完整可执行的技术方案，严禁把计划写成「已闭环 N 项硬伤」补丁清单或残留「核验修订版」式补丁章节。
- **单次合并定稿节奏**：
  - **无待拍板项**（仅有可自动吸收的工程硬伤）：直接内化修补并整洁重整计划工件，在聊天正文呈报核验摘要。
  - **有待拍板项**（存在 🔵 `horizon_tradeoffs` 或升格待拍板项）：先在聊天正文呈报核验结论并请用户拍板，**暂不落盘半成品补丁版计划**；待用户拍板后，一次性把「原方案 + 工程硬伤修补 + 获采纳项」合并重整为干净终稿（避免改两次成缝合怪）。
  - **两栏均为 `无`**：不重写原计划，直接呈报通过。

## 核验后派工

`/grill-me`、`/plan`、`/bbx-plan-max` 属于只读规划态。写重大计划工件时开启 `RequestFeedback: true`，呈报核验结论后以宿主原生 `Proceed` 或用户明确开工指令进入执行。

按 [GEMINI.md](../../rules/GEMINI.md) 的范围原地编辑文档、配置、薄接口签名或数行微调。实质性源码改动按 [WORKFLOWS.md](../../rules/WORKFLOWS.md) 直接交给 Codex。

1. 用 `bbx_work` 或 `bbx work` 派工，传 `agy_session` 或 `--agy-session <cid>` 零拷贝交接上下文。单任务直接给 `intent` 和 `verify_cmd`，并行派工按互不重叠的写入范围给切片和批次级验测。单片有两个可行实现时可用 `race=2`，用 `protect` 保护验测引用的脚本。多波次计划共用同一个 `feat/<slug>`，每波合流后再从该 HEAD 派下一波，中途禁止 `merge-main`。
2. 运行时检查 `git_fence`，在临时检出副本执行冻结验测，通过后自动落票。待合流批次按 [WORKFLOWS.md](../../rules/WORKFLOWS.md) 用 `bbx_land_batch` 并设 `handoff=true`，或用 `bbx land-batch --handoff`。规约缺项、需要探路、异常中断或交付失败时按需唤 `bbx-squad-lead`。
3. 用 `bbx_exec` 或 `bbx exec` 对交付工作区做常规实证审查，传 AGY 会话 ID，使用 `cow` 和并行审查。AGY 亲自核对最终 `git diff`，按变更面做相称验收并核对主干漂移。
4. 在最终 `child_wt` 做确定性预检，确认工作树干净、主干可快进、门禁通过且 HEAD 对应受验提交。在聊天正文报告分支、`verified_sha`、累计改动、实测命令与结果、实质假设及遗留问题。
5. 无人值守的 `/goal` 或仅要求输出审阅结果的任务在干净的 `feat/<slug>` 结束，跳过合并调用与确认。需要合回主干时，先在同回合正文呈报简洁 PR 审阅摘要，再用 `bbx_merge_main` 或 `bbx merge-main` 提交报告中的 SHA。在 `PreToolUse` 中，`update-spec` 返回宿主 `ask`，由宿主按用户审批设置裁决。`merge-main`（CLI 与 MCP），以及主控执行 `git merge`、`git rebase`、`git reset` 等原生合并或破坏性 Git 命令、`git push`、`gc --apply` 或发布脚本时，钩子均返回 `force_ask`，须由用户逐次确认。

`/learn` 和会话纠偏先记入工作区本地 `LEARNINGS.md`，与 `TODO.md`、`IDEAS.md` 一起用 `.git/info/exclude` 隔离，平时按需读取。获用户明确授权才提炼合入项目根 `AGENTS.md` 或更新规则，合入后清理已吸收条目。细则见 [GEMINI.md](../../rules/GEMINI.md)。
