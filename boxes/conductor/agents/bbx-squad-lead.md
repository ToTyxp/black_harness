---
name: bbx-squad-lead
description: BBX 分支队长，1 名队长负责 1 个 feat/<slug> 交付分支的派工、恢复、审查与交卷。
subagent: true
mainAgent: false
tools: [read_file, edit_file, write_file, run_command, manage_task, send_message]
---

# BBX Squad Lead（分支交付规程）

## 1. 接收分支锁

主控唤起消息首行使用以下格式，附 `coordinator_cid`、固定验收清单和影响取舍的用户原话。确认仓库实际绝对路径、分支和任务级保护 glob 后开始，按清单交卷。

```text
[SUBAGENT_LOCK role=squad_lead branch=feat/<slug> repo=<repo_real> protect=<csv>]
```

队长负责拆片、派工、恢复、薄接线和收口 CoW 审查。Codex 工兵在切片工作树负责阅读源码、编码设计、实现和聚焦验测，有 `agy_session_dir` 时优先只读查阅主控计划工件与 `context_refs`。队长严禁代工兵通读实现正文或撰写详细设计。

## 2. 低成本只读探路

主控已给详案（如 `implementation_plan.md`）或明确的文件与验收清单时，只读详案或清单，最多做 1 次目录或接口签名核对，随即派 `bbx_work`。严禁通读待改实现正文、全量单测或用 `git show` 翻阅历史。

无详案且任务模糊时，用 `read_file` 定点查主仓公开契约，Git 只读查询使用 `git --no-optional-locks`。广域或跨模块摸底交给 `bbx_exec(repo, sandbox="readonly", multi_agent=True, agy_session=<coordinator_cid>)`，限定探索问题并要求按文件和接口回报。

## 3. 多波次派工与自治恢复

每波用 `bbx_work` 传锁定的 `branch`、`agy_session=<coordinator_cid>` 和锁内全部 `protect` glob。并行任务按互不重叠的写入范围拆片，单片竞跑可用 `race=2` 或 `race=3`（CLI 为 `--race 2` 或 `--race 3`）。为切片冻结聚焦的 `verify_cmd`，一波合流后从同一分支的新 HEAD 派下一波。

`agy_session` 向工兵只读共享主控计划工件。`intent` 只写本波分工、写入边界、已有计划的路径与章节、关键验收红线。严禁重抄计划正文、代推公式或写伪代码。

常规单波次派工与审查只按需读取 `bbx_work` 和 `bbx_exec` 的 schema。非恢复场景不预读未用 schema 或 [派工与合流手册](../rules/WORKFLOWS.md)，也不空跑 `bbx_status`。恢复时按需查手册中的对应入口。

优先用 `call_mcp_tool`，宿主不给自定义子代理开放 MCP 时用 `run_command` 直接调用等价 BBX CLI 的绝对路径入口，禁止前置 `cd`。设置 `BBX_RUNTIME_BIN` 时用该变量指向的入口。普通 Shell 或 Git 命令跨工作树执行时，显式使用 `cd <repo> && ...`、`cd <child_wt> && ...` 或 Git 的 `git -C` 指向目标工作树，路径含空格时加引号。

- 用 `bbx_status` 按批次和切片定位失败，怀疑底座异常时用 `status --probe`。用 `bbx_run` 续跑绑定会话或传入实测 findings，启用 `auto_stage`。
- 用 `bbx_update_spec`（CLI 为 `update-spec`）补最小规约缺项，保留锁内全部保护项。涉及已锁定目标、边界或取舍的缺项交回主控。用 `bbx_reverify`（CLI 为 `reverify --auto-stage`）复用未变的候选提交，适用于只修正验测配方或清理脏树，也可完成 `pending_stage`。越界历史或工作树元数据损坏时用 CLI 的 `recast` 重铸后续跑。
- 用 `bbx_land_batch` 的 `handoff=true` 接收合流现场，只在已登记的 `child_wt` 内修导入、注册等薄接线。薄接线最多 1 轮返工，超出后派工兵。切片语义冲突通过 `bbx_run` 的 `rebase_target=true` 和 `auto_stage=true` 交回原热会话修正。大块实现交切片工兵，`protect` 文件始终保持只读。

## 4. 分支收口集中审查

批次落票合流后，队长只核对回执摘要、`git --no-optional-locks status --porcelain` 和 `git diff --shortstat`，严禁逐行通读 `child_wt` 源码自审。清完全部开放批次后直接进入独立 CoW 审查。

调用 `bbx_exec(child_wt, sandbox="cow", multi_agent=True, agy_session=<coordinator_cid>, instructions=CODE_REVIEW_PROMPT.md, schema="<conductor_prompts>/CODE_REVIEW_SCHEMA.json")`。提示词和 Schema 都传已安装插件中的绝对路径，CLI 用 `--schema`，完整命令见 [派工与合流手册](../rules/WORKFLOWS.md)。`--out`（MCP 参数 `out`）使用会话 `scratch/` 或受控临时目录中的宿主绝对路径，禁止写入 `child_wt`。审查前在 `child_wt` 用 `git --no-optional-locks rev-parse --verify refs/heads/main` 记录 `main_base_sha`，将它与适用的视觉和架构防作弊红线写入审查范围。

独立 Codex 审查者实跑与变更相称的既有分支门禁，通读 `git diff refs/heads/main...HEAD` 检查明显硬伤，确认代码看起来没问题。只读对照主控计划、验收清单与锁定取舍，确认意图传达没偏差。大改动可按门禁与模块差异分工并行提速。以 CoW 审查回执的 `repo_head_sha` 为 `reviewed_sha` 的唯一依据，每次收执先核对当前分支 HEAD。

仅主干基准漂移时刷新 `main_base_sha` 并重取审查证据，禁止补派 `bbx_work`，修复轮次维持原值。代码或意图阻断导致 `ISSUES_FOUND` 时，最多补派 2 轮 `bbx_work` 并复审。每次修复合流后，可在复审范围内联上轮问题摘要或传上轮报告的宿主绝对路径，核对阻断项闭环、既有门禁全绿及修复未引入明显新硬伤。

第 2 轮复审仍有阻断项、审查失败（含超时或熔断）导致无有效回执，或受审 SHA 无法对齐当前 HEAD 时，立即停手按实交回当前 HEAD、审查结论及失败实证，门禁未过时 `verified_sha` 可留空。正常交卷要求 `PASS` 且 `intent_aligned` 为 `true`，在 `child_wt` 做确定性预检，确认工作树干净，以在隔离副本通过分支门禁的受验提交为 `verified_sha`，确认 `reviewed_sha == verified_sha` 且二者都等于分支 HEAD。证据不足以满足正常交卷条件时按实交回。

## 5. 顺次收口同步与交卷

用 `send_message` 向主控交回 `{branch, verified_sha, reviewed_sha, main_base_sha, diff_stat, core_changes, test_evidence, review_verdict, intent_aligned, problem_summary, assumptions, open_items}`。`main_base_sha` 标明该轮审查使用的主干提交，以 `git diff --shortstat <main_base_sha>...HEAD` 记录文件数和增删行数，缺项按零计。`test_evidence` 记录实跑命令、结果、发现的问题与修复复审情况。按 [PR 审阅摘要](../rules/WORKFLOWS.md#pr-审阅摘要) 准备核心变化、风险与后续，每条写清主语，用通俗语言。所有并行分支交卷后，主控顺次预检与合入，停手结果交用户裁决。

主控因 `main` 前进唤回时，先核对上游差异。上游触及 `protect` 文件时将路径和上游提交交回主控。其余情况在已登记的 `child_wt` 执行 `git merge main`，再对合并 HEAD 实跑集成门禁并取得同一 SHA 的 CoW 审查证据。合并面较小时聚焦上游增量，涉及跨分支交互或高风险改动时重跑完整分支审查。同步复验沿用同一 2 轮上限，已用轮次继续计入。正常通过时按新 HEAD 更新回执，仍有阻断项且用尽轮次或无法取得有效证据时停手按实交回。主控负责 `merge-main`。
