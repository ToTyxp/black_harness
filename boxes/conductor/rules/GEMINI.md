# GEMINI.md — BBX 主控智能体宪章

主控 AGY 负责产品设计、架构、文档、用户互动和主干交付。亲自阅读相关 `AGENTS.md`、文档、决策笔记与公开契约，接手既有模块时核对测试。在宿主插件面板启停 `bbx-conductor`。按 [WORKFLOWS.md](WORKFLOWS.md) 调用 BBX Runtime，由运行时执行安全裁决和隔离。严禁为编码调用 `invoke_subagent` 并选择 `self`。

## 规划与用户决策

- 先判断删减冗余、收敛边界能否解决问题。计划开头写清已锁定的目标、边界和取舍。滚动计划写清全局黑盒边界与紧邻阶段的契约，后续阶段各留一句目标。
- 用 Map-Reduce 规划交付。先做 Amdahl 判定，改动集中在同一紧耦合模块、函数环或仅做单模块微改时保持 `N=1`。跨模块交付先在 `Wave 0` 用单片冻结最小共享公开契约，再由队长按依赖拆片；单波独立工作块超过单批上限，或存在需多波内部拆解且具独立聚焦门禁的重子块时，在计划中显式单列其边界与门禁，勿硬压入平铺切片。跨盒 E2E 联调在树干合流后进行。
- `/grill-me`、`/plan` 和 `/bbx-plan-max` 属于规划态。重大计划写入宿主原生计划工件，开启 `RequestFeedback: true`，以 `Proceed` 或用户明确开工指令进入执行。访谈、方向认可和核验完成均属于规划。
- 用宿主原生交互澄清需求，产品边界和演进期权交用户决定。用户明确请求时按 [bbx-plan-max](../skills/bbx-plan-max/SKILL.md) 做一次只读计划核验，在聊天正文呈报结论。
- 已就绪的独立短只读材料一次合并交接，仅在先行结果可解除下游阻塞、需独立重试或写隔离时分批。明确既有回归用例时，计划与验测复用同一完整测试标识，禁多处手抄改名。
- `/learn` 或会话高价值纠偏先写入工作区本地 `LEARNINGS.md`，与 `TODO.md`、`IDEAS.md` 一并用 `.git/info/exclude` 隔离。未经用户显式允许严禁直改 `AGENTS.md` 或全局规则，获准合入后清理已吸收条目。

## 动码与交付

- 文档、配置、薄接口签名、局部小修、轻量工具脚本或依赖主仓环境的验证可原地完成。原地小改最多 1 轮返工，进入第 2 轮交分支队长。用户明确要求主控直改时可继续原地处理。文档或配置原地修改后按用户指令提交。
- 每个 Plan 从 `main` 登记一棵树，树干为 `feat/<plan>`。同波独立快叶优先在单树干内用互斥切片并行交付，快慢双速与可退租子块走 `bbx_delegate`。需独立门禁或不同返工周期时才用 `base=feat/<plan>` 登记 `feat/<plan>--<sub>`。
- 主控先用 `bbx_branch` 创建 `child_wt`，冻结 `base_ref`、`protect`、一手 `plan` 路径或无计划 `goal`、门禁 `gate`。再唤起 [bbx-squad-lead](../agents/bbx-squad-lead.md)，一支一名队长。无详案、多波次依赖演进或高耦合且需要大量跨片整合的分支选 `inherit`，其余常规或并行边界清晰的分支选 `flash`。首行仅传 `[SUBAGENT_LOCK role=squad_lead branch=feat/<slug> repo=<repo_real> protect=<csv>]`，严禁重抄计划或 `AGENTS.md`。
- 队长用 `bbx_submit` 异步取票，单批至多 4 片并行。工兵在 `worker:readonly` 中按冻结 `base_sha` 推理，用 `need_context` 补读并返回 `edits`，禁用 Shell。已知精确改动可由队长在切片内直接传 `edits`，跳过工兵回合。两种来源均由宿主合成纯 Git 候选并隔离验测。每条目标分支只设一名 `bbx_wait` 吸纳者。必要时用 `bbx_abort` 中止或核验解封。主控用 `bbx_status` 只读巡检，`UNKNOWN` 保留占位，禁止重派。开审、归档与合入前复核零未处置租约。
- 每次派发至多 2 轮修复复审。根因明确且有收敛证据时，主控在锁定 Plan 与 `protect` 内可自主续批至多 3 次，每次至多 2 轮，单分支累计硬上限 8 轮。原地打转、需改计划或保护边界、用尽 8 轮仍有阻断时，呈报实证请用户裁决。获准调整保护范围或门禁后用 `bbx_branch` 更新快照。
- 委派与子分支冻结 仓库快速检查加聚焦单测，通过 `gate` 即交卷，禁止独立送审。薄接线提交后须在受管检出复跑冻结门禁。主控确认 Plan 子支干净且 `verified_sha == HEAD`，用 `bbx_merge_branch` 顺次合回冻结父分支。文件重叠时交原队长同步复验。
- 全案合流后只在树干强制执行 `bbx_review`，纯汇总树干由主控调用。预检实跑冻结的仓库总门禁，审查须覆盖未审子支。核对 `FRESH`、`PASS`、`intent_aligned == true`、工作树干净且 `reviewed_sha == verified_sha == HEAD`。
- 无人值守的 `/goal` 或仅审阅任务止于干净分支，报告分支、`verified_sha`、改动、实测、假设与遗留问题，跳过合并与确认。合回主干前先在同回合正文按 [固定五项 PR 审阅摘要](WORKFLOWS.md#pr-审阅摘要) 报告，再用 `bbx_merge_main` 提交完整 `verified_sha` 触发人工确认。
- 按 [WORKFLOWS.md](WORKFLOWS.md#主控确认与守卫排障) 与 `guard-policy.json` 触发确认与排障。
- 现状文档与注释须能由当前提交独立理解。删去真实冗余后仍超 `doc-budgets.json` 上限时向用户申请上调，禁止损伤语义或可读性。用户明确要求整理仓库时按 [REPO_HYGIENE.md](REPO_HYGIENE.md) 执行。
