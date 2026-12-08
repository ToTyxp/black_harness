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

按 [GEMINI.md](../../rules/GEMINI.md) 可原地处理小改，最多 1 轮返工，用户明确要求主控直改时走直改通道。隔离分支按 [WORKFLOWS.md](../../rules/WORKFLOWS.md) 交分支队长。

1. 每个 `feat/<slug>` 唤起一名 `bbx-squad-lead`，按编排复杂度选模。无详案、多波次依赖演进或复杂跨片薄接线恢复选 `inherit`。其余主控已给详案的单波次或清晰并行分支选 `flash`，与底层代码复杂度无关。传 `[SUBAGENT_LOCK role=squad_lead branch=feat/<slug> repo=<repo_real> protect=<csv>]`、`coordinator_cid` 和固定验收清单，按任务选择保护 glob。
2. 队长用 `bbx_work` 或 `bbx work` 派工，传锁定分支、全部保护 glob 和主控会话 ID（`agy_session` 或 `--agy-session <cid>`）。多波次共用同一个 `feat/<slug>`，每波合流后从该 HEAD 派下一波，中途禁止 `merge-main`。队长负责切片恢复和 `child_wt` 薄接线。
3. 队长用 `bbx_exec` 或 `bbx exec` 在 `cow` 副本实跑既有门禁并通读差异，确认代码看起来没问题，对照锁定计划确认意图传达没偏差。`--out` 放会话 `scratch/` 或受控临时目录，禁止写入 `child_wt`。主控禁止下达「直到 `PASS`」的无上限返工指令。队长最多补派 2 轮修复并复审，可内联上轮问题摘要或传上轮报告的宿主绝对路径。第 2 轮复审仍有阻断项、无有效回执或受审 SHA 无法对齐当前 HEAD 时，立即停手按实交回主控。主控不得调用 `merge-main`，向用户呈报并交用户裁决。正常交卷前在最终 `child_wt` 做确定性预检，确认工作树干净且受审、受验和交付 HEAD 一致，交回 `reviewed_sha`、`verified_sha`、累计改动、实测证据与实质假设。
4. 主控等全部并行分支交卷后按证据和快进预检顺次收口。分叉时用 `send_message` 让原队长在 `child_wt` 执行 `git merge main`，对合并 HEAD 做集成复验并更新审查回执，沿用同一 2 轮上限。上游触及保护项时由主控处理。合入前核对 `reviewed_sha == verified_sha`。
5. 无人值守的 `/goal` 或仅要求输出审阅结果的任务在干净的 `feat/<slug>` 结束，跳过合并调用与确认。需要合回主干时，先在同回合正文呈报简洁 PR 审阅摘要，再用 `bbx_merge_main` 或 `bbx merge-main` 提交报告中的 SHA。在 `PreToolUse` 中，主控的 `update-spec` 返回宿主 `ask`，由宿主按用户审批设置裁决。`merge-main`（CLI 与 MCP），以及主控执行 `git merge`、`git rebase`、`git reset` 等原生合并或破坏性 Git 命令、`git push`、`gc --apply` 或发布脚本时，钩子均返回 `force_ask`，须由用户逐次确认。

`/learn` 和会话纠偏先记入工作区本地 `LEARNINGS.md`，与 `TODO.md`、`IDEAS.md` 一起用 `.git/info/exclude` 隔离，平时按需读取。获用户明确授权才提炼合入项目根 `AGENTS.md` 或更新规则，合入后清理已吸收条目。细则见 [GEMINI.md](../../rules/GEMINI.md)。
