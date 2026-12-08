---
trigger: model_decision
description: BBX 隔离编队、异常恢复、验测交付与审查手册。
---

# BBX 派工与合流手册

主控使用 8 个原生 MCP 工具。CLI 提供对应的 8 个子命令及 `recast`、`gc`，共 10 个。示例使用 `~/.gemini/config/plugins/bbx-runtime/bin/bbx`，设置 `BBX_RUNTIME_BIN` 时改用该变量指向的可执行文件。替换参数占位符并为实际文件路径加引号。MCP 的仓库和文件参数传宿主绝对路径。示例提示词路径指向已安装的 `bbx-conductor/prompts/`。队长将审查输出 `--out`（MCP 参数 `out`）设为会话 `scratch/` 或受控临时目录中的宿主绝对路径，禁止写入 `child_wt`。

| 用途 | MCP 工具 | CLI 等价入口 |
| --- | --- | --- |
| 核心 · 隔离派工 | `bbx_work` | `bbx work` |
| 核心 · 探路与审查 | `bbx_exec` | `bbx exec` |
| 核心 · 合回主干 | `bbx_merge_main` | `bbx merge-main` |
| 核心 · 查询状态 | `bbx_status` | `bbx status` |
| 恢复 · 运行或续跑切片 | `bbx_run` | `bbx run` |
| 恢复 · 合流到交付分支 | `bbx_land_batch` | `bbx land-batch` |
| 恢复 · 更新切片规约 | `bbx_update_spec` | `bbx update-spec` |
| 恢复 · 复验与落票 | `bbx_reverify` | `bbx reverify` |

重大计划以宿主原生 `Proceed` 或用户明确开工指令进入执行。已明确的常规任务直接派工，可跳过 `/plan`。按 [GEMINI.md](GEMINI.md) 决定原地编辑范围。

## 三层分支交付

主控管理 `main` 与用户验收，唤起 [bbx-squad-lead](../agents/bbx-squad-lead.md) 时按编排复杂度选模。无详案、多波次依赖演进或复杂跨片薄接线恢复选 `inherit`。其余主控已给详案的单波次或清晰并行分支选 `flash`，与底层代码复杂度无关。

每名队长负责一个交付分支 `feat/<slug>` 及其 `child_wt`，负责拆片、派工、恢复、薄接线和收口 CoW 审查。独立 `wt-*` 中的 Codex 工兵负责查阅主控计划工件和源码、编码设计、实现与聚焦验测。主控交接固定验收清单、锁定取舍和 `coordinator_cid`，消息首行使用分支锁。主控禁止下达「直到 `PASS`」的无上限返工指令。

```text
[SUBAGENT_LOCK role=squad_lead branch=feat/<slug> repo=<repo_real> protect=<csv>]
[SUBAGENT_LOCK role=squad_lead branch=feat/runtime repo=/path/to/repo protect=AGENTS.md,docs/architecture.md,tests/contracts/**]
```

按任务选择 `protect=` 的仓库相对 glob。示例保护治理文件和既有验测，若任务允许修改架构文档则从锁中移除该文档。路径含空格时用引号包裹对应字段值。守卫同时限制队长在 `child_wt` 的写入，并要求工兵有效 `scope.protected` 覆盖锁内全部 glob。队长优先用 MCP，宿主不给自定义子代理开放 MCP 时直接调用等价 BBX CLI 的绝对路径入口。

## `bbx_work` 隔离派工

派工和审查都传主控的 `coordinator_cid`，MCP 用 `agy_session`，CLI 用 `--agy-session <cid>`。BBX 按会话 ID 零拷贝交接上下文，队长在 `intent` 写本波分工、写入边界、已有计划的路径与章节、关键验收红线。

- **N=1 单任务**。传 `intent`、交付分支 `branch` 和必填的可执行 `verify_cmd`，直接运行单切片，无需 `slices.json`。默认全仓可写，可用 `allow` 收窄、用 `protect` 透传锁内全部 glob，并通过 `context_refs` 指向仓内接口、契约和测试。
- **N>1 并行切片**。用 `slices` 传数组，或用 `slices_file` 指向 JSON 文件。按核心实现模块划分互不重叠的写入范围。每片写清标识、意图、目标、`scope.allowed`、`scope.protected`、`context_refs` 和验收条件。切片缺省的 `verify_cmd` 继承批次级 `verify_cmd`，单片可覆盖。批次 `protect` 与每片的 `scope.protected` 取并集。分支锁使用 `--slices-file` 时必须在批次 `--protect` 透传锁内全部 glob。
- **单片候选竞跑**。遇到两种可行实现时常规使用 `race=2`。支持 1 至 3 路，1 为单路。候选在独立工作树使用同一规约和验测，运行时择一落票。若 `verify_cmd` 引用仓内测试或验测脚本，用 `protect` 覆盖这些文件，保证各候选接受同一验收条件。

多波次派工始终传同一个交付分支 `feat/<slug>`。待本波合流后，从该分支的新 HEAD 派下一波，中途禁止 `merge-main`。

用运行时返回的 `run_id` 和切片标识跟踪交付。运行时检查 `git_fence`，在不含 `.git/info/exclude` 与未追踪本地配置（如 `.env.local`）的独立临时检出副本执行冻结的 `verify_cmd`，通过后自动落票。所有来源的有效 `verify_cmd`（含 `--slices-file`）都过同源静态校验。编写 `verify_cmd` 时优先使用聚焦且离线可复现的检查命令，构建型或 JS/TS 仓库应把工具链路径、离线依赖安装、工作区包构建与测试写进同一条脱离未追踪本地配置的配方。

```text
~/.gemini/config/plugins/bbx-runtime/bin/bbx work <repo> --branch feat/<slug> --intent "<intent>" --verify-cmd "<verify_cmd>" --protect '["AGENTS.md","docs/architecture.md","tests/contracts/**"]' --agy-session <cid>
~/.gemini/config/plugins/bbx-runtime/bin/bbx work <repo> --branch feat/<slug> --goal "<goal>" --slices-file <slices_file> --verify-cmd "<default_verify_cmd>" --protect '["AGENTS.md","docs/architecture.md","tests/contracts/**"]' --agy-session <cid>
~/.gemini/config/plugins/bbx-runtime/bin/bbx work <repo> --branch feat/<slug> --intent "<intent>" --verify-cmd "<verify_cmd>" --race 2 --protect '["AGENTS.md","docs/architecture.md","tests/contracts/**"]' --agy-session <cid>
```

## `bbx_exec` 探路与实证审查

队长按 [只读探路规程](../agents/bbx-squad-lead.md#2-低成本只读探路) 依据主控详案或文件与验收清单直接派工，无详案且任务模糊时定点查公开契约，将广域摸底交给 `readonly` 和 `multi_agent=true`。按用户要求进行的计划核验也使用 `readonly`，档位与输入见 [bbx-plan-max](../skills/bbx-plan-max/SKILL.md)。

队长在分支波次全部合流后调用 `bbx_exec(sandbox='cow', multi_agent=true, agy_session=..., schema="<conductor_prompts>/CODE_REVIEW_SCHEMA.json")`，把登记的 `child_wt` 作为 `repo`，为 `instructions` 传已安装的审查提示词绝对路径。按 [队长审查规程](../agents/bbx-squad-lead.md#4-分支收口集中审查) 在审查范围中注明 `main_base_sha`。审查者在隔离副本实跑既有门禁并通读主干到 HEAD 的分支差异，确认代码看起来没问题。只读对照主控会话确认意图传达没偏差。小改动直接审查，大改动可按门禁与模块差异分工并行提速。

以 CoW 审查回执的 `repo_head_sha` 为 `reviewed_sha` 的唯一依据。仅主干基准漂移时刷新 `main_base_sha` 重取证据，禁止补派 `bbx_work`，修复轮次维持原值。其余 `ISSUES_FOUND` 最多补派 2 轮 `bbx_work` 并复审，复审可内联上轮问题摘要或传上轮报告的宿主绝对路径。第 2 轮复审仍有阻断项、无有效回执或受审 SHA 无法对齐当前 HEAD 时，队长立即停手按实交回当前 HEAD、审查结论与失败实证。

```text
~/.gemini/config/plugins/bbx-runtime/bin/bbx exec <repo> --sandbox readonly --multi-agent --agy-session <cid> --instructions <conductor_prompts>/PLAN_AUDIT_PROMPT.md --prompt <discovery_scope> --out <discovery_out> --effort <level>
~/.gemini/config/plugins/bbx-runtime/bin/bbx exec <child_wt> --sandbox cow --multi-agent --agy-session <cid> --instructions <conductor_prompts>/CODE_REVIEW_PROMPT.md --schema <conductor_prompts>/CODE_REVIEW_SCHEMA.json --prompt <review_scope> --out <review_out> --effort <level>
```

按用户指定的模型传 `--model <model>`。手工双席盲审按用户指定的范围与档位执行。两席在目标工作树外的 `scratch/` 分别准备和读取自己的工件，各做一次只读审阅，主控汇总共同硬伤和各自发现的演进期权。

## `bbx_merge_main` 主干交付

队长在最终 `child_wt` 做确定性预检。用 `git --no-optional-locks status --porcelain` 确认工作树干净，在 CoW 副本实跑与影响面相称的分支门禁，以通过门禁的受验提交为 `verified_sha`。确认 `reviewed_sha == verified_sha` 且与分支 HEAD 一致，按 [队长交卷规程](../agents/bbx-squad-lead.md#5-顺次收口同步与交卷) 向主控交回证据和摘要素材。停手交回时门禁未过可留空 `verified_sha`，主控不得调用 `merge-main`，直接向用户呈报阻断项或失败实证，由用户决定定向修复、接受限制并记为待办或调整边界。

主控信任队长交卷，按回执核对范围、审查与验测证据。等全部并行分支交卷后才顺次合入，逐支检查工作树、HEAD 及 `git merge-base --is-ancestor refs/heads/main HEAD` 的快进条件。若前一支合入或其他窗口推进 `main` 导致分叉，用 `send_message` 让原队长在已登记的 `child_wt` 执行 `git merge main`。队长遇上游触及锁内 `protect` 文件时交回主控，否则对新合并 HEAD 重跑集成门禁并更新审查证据。同步复验沿用同一 2 轮上限，已用轮次继续计入。通过时交回同一 SHA 的新回执供预检，用尽轮次仍有阻断项或无法取得有效证据时停手按实交回。

无人值守的 `/goal` 或仅要求输出审阅结果的任务在干净的 `feat/<slug>` 结束。报告分支、`verified_sha`、累计改动、实测命令与结果、实质假设及遗留问题，跳过合并调用与确认。

在 `PreToolUse` 中，主控的 `update-spec` 返回宿主 `ask`，由宿主按用户审批设置裁决。`merge-main`（CLI 与 MCP），以及主控执行 `git merge`、`git rebase`、`git reset` 等原生合并或破坏性 Git 命令、`git push`、`gc --apply` 或发布脚本时，钩子均返回 `force_ask`，须由用户逐次确认。需要合回主干时，先在同回合正文按下方模板呈报 PR 审阅摘要。门禁全过、审查 `PASS` 且 `intent_aligned` 为 `true` 时，用 `bbx_merge_main` 或 `bbx merge-main` 提交完整的 `verified_sha` 触发人工确认。遇其他窗口的未提交改动时保留现场，待清理后重试同一 SHA。

```text
~/.gemini/config/plugins/bbx-runtime/bin/bbx merge-main <repo> feat/<slug> <verified_sha> --cleanup
```

### PR 审阅摘要

```markdown
## PR 审阅摘要

- **合入目标**：`<branch>` → `main`（`<7位SHA>` · 可快速合入 / `<或具体阻塞状态>` · `<N> 文件 +<ins>/-<del>`）
- **核心变化**（每条写清主语，只说能力与边界变化，不列函数名与实现细节，最多 4 条）：
  - `<主体> <变化了什么>`
- **验证情况**（每条写清主语，默认全过才提交，只报告出现过的问题与处理结果；无异常则写「全部验证均已通过，未发现问题」）：
  - `<主体> <发现的问题与修复复审结果>`
- **风险与假设**（每条写清主语，用自然语言分点写清实际限制，不用内部黑话；无则写「无」）：
  - `<主体> <存在的前提或限制>`
- **待办 / 后续**（每条写清主语，分点写清合并后的具体动作；无则写「无」）：
  - `<主体> <接下来需要做什么>`
```

## `bbx_status` 运行状态

按仓库、批次和切片逐级查看账本。查询仓库时，`bbx_status` 不传 `run_id` 则返回近期批次与合入记录的轻量摘要，传 `run_id` 可查批次明细。常规派工无需在冷启动时空跑 `bbx_status`，有恢复或排查需求时按需查询。用 `pool=true` 查看热池，用 `probe=true` 运行健康探测，需要近期账本统计时加 `stats=true`。

```text
~/.gemini/config/plugins/bbx-runtime/bin/bbx status <repo> <run_id> <slice_id>
~/.gemini/config/plugins/bbx-runtime/bin/bbx status --pool
~/.gemini/config/plugins/bbx-runtime/bin/bbx status --probe --stats
```

## 高频恢复

队长使用绑定分支的批次处理缺项、异常中断与交付失败，维持锁内保护范围。

- **`bbx_run`**。启动待运行切片或用 `continue=true` 恢复绑定会话。可用 `findings` 传失败证据和修正要求。将 `auto_stage` 设为 `true`，通过验测后自动落票。遇 `CLONE_DIRTY` 时先看回执中的 `dirty_paths`，用 `continue=true` 交原工兵清理未忽略文件。
- **`bbx_land_batch`**。记录交付分支基线，同批切片取得 `staged_oid` 后对待合流批次设置 `handoff=true`。队长可在已登记的 `child_wt` 修正薄接口接线，最多 1 轮返工，超出后交工兵。涉及切片语义的冲突用 `bbx_run` 的 `rebase_target=true` 和 `auto_stage=true` 交回原热会话，以当前交付分支为基准修正并复验，再完成合流。
- **`bbx_update_spec`**。队长在绑定分支提交最小 JSON 补丁，保留全部锁内保护项，并让切片续跑或复验。此调用由分支锁校验；主控发起的调用走宿主 `ask`。
- **`bbx_reverify`**。候选提交未变且只修正 `verify_cmd`（任务意图、验收与写入范围未变，含最近真实工兵回合已过 `git_fence` 提交但因验测环境返回 `blocked` 的切片）或清理脏树时，优先复验，避免额外工兵回合。设置 `auto_stage=true` 可在通过后自动落票，也可恢复 `pending_stage`。

```text
~/.gemini/config/plugins/bbx-runtime/bin/bbx run <repo> <run_id> <slice_id> --continue --auto-stage
~/.gemini/config/plugins/bbx-runtime/bin/bbx land-batch <repo> <run_id> --handoff
~/.gemini/config/plugins/bbx-runtime/bin/bbx run <repo> <run_id> <slice_id> --rebase-target --auto-stage
~/.gemini/config/plugins/bbx-runtime/bin/bbx update-spec <repo> <run_id> <slice_id> --patch '{"verify_cmd":"<verify_cmd>"}'
~/.gemini/config/plugins/bbx-runtime/bin/bbx reverify <repo> <run_id> <slice_id> --auto-stage
```

## CLI 专用恢复与清理

切片提交历史越界或工作树元数据损坏（如 `WORKER_GIT_DENY`）时用 `recast` 归档坏目录并从可信基线重铸，随后按状态续跑；严禁手删 `.task-tmp/` 或在 `child_wt` 手工 `cherry-pick` 未落票提交。用 `gc` 查看可回收的工作树和引用，仅主控可在确认清单后用 `gc --apply` 请求执行清理。

```text
~/.gemini/config/plugins/bbx-runtime/bin/bbx recast <repo> <run_id> <slice_id> --reason "<reason>"
~/.gemini/config/plugins/bbx-runtime/bin/bbx gc <repo>
```
