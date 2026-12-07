---
trigger: model_decision
description: BBX 隔离编队、异常恢复、验测交付与审查手册。
---

# BBX 派工与合流手册

主控使用 8 个原生 MCP 工具。CLI 提供对应的 8 个子命令及 `recast`、`gc`，共 10 个。示例使用 `~/.gemini/config/plugins/bbx-runtime/bin/bbx`，设置 `BBX_RUNTIME_BIN` 时改用该变量指向的可执行文件。替换参数占位符并为实际文件路径加引号。MCP 的仓库和文件参数传宿主绝对路径。示例提示词路径指向已安装的 `bbx-conductor/prompts/`。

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

## `bbx_work` 隔离派工

派工和审查都传当前 AGY 会话 ID，MCP 用 `agy_session`，CLI 用 `--agy-session <cid>`。BBX 按会话 ID 零拷贝交接上下文，主控只需补充任务意图、写入范围和验收条件。

- **N=1 单任务**。传 `intent`、交付分支 `branch` 和必填的可执行 `verify_cmd`，直接运行单切片，无需 `slices.json`。默认全仓可写，可用 `allow` 收窄、用 `protect` 排除受保护路径，并通过 `context_refs` 指向仓内接口、契约和测试。
- **N>1 并行切片**。用 `slices` 传数组，或用 `slices_file` 指向 JSON 文件。按核心实现模块划分互不重叠的写入范围。每片写清标识、意图、目标、`scope.allowed`、`scope.protected`、`context_refs` 和验收条件。切片缺省的 `verify_cmd` 继承批次级 `verify_cmd`，单片可覆盖。
- **单片候选竞跑**。遇到两种可行实现时常规使用 `race=2`。支持 1 至 3 路，1 为单路。候选在独立工作树使用同一规约和验测，运行时择一落票。若 `verify_cmd` 引用仓内测试或验测脚本，用 `protect` 覆盖这些文件，保证各候选接受同一验收条件。

多波次派工始终传同一个交付分支 `feat/<slug>`。待本波合流后，从该分支的新 HEAD 派下一波，中途禁止 `merge-main`。

用运行时返回的 `run_id` 和切片标识跟踪交付。运行时检查 `git_fence`，在不含 `.git/info/exclude` 与未追踪本地配置（如 `.env.local`）的独立临时检出副本执行冻结的 `verify_cmd`，通过后自动落票；编写 `verify_cmd` 时优先使用聚焦且离线可复现的检查命令，构建型或 JS/TS 仓库应把工具链路径、离线依赖安装、工作区包构建与测试写进同一条脱离未追踪本地配置的配方。

```text
~/.gemini/config/plugins/bbx-runtime/bin/bbx work <repo> --branch feat/<slug> --intent "<intent>" --verify-cmd "<verify_cmd>" --agy-session <cid>
~/.gemini/config/plugins/bbx-runtime/bin/bbx work <repo> --branch feat/<slug> --goal "<goal>" --slices-file <slices_file> --verify-cmd "<default_verify_cmd>" --agy-session <cid>
~/.gemini/config/plugins/bbx-runtime/bin/bbx work <repo> --branch feat/<slug> --intent "<intent>" --verify-cmd "<verify_cmd>" --race 2 --protect '["tests/**"]' --agy-session <cid>
```

## `bbx_exec` 探路与实证审查

探查陌生模块时，从 `bbx-steward status <repo>` 的 `atlas_audit_path` 定位当前接口签名、源码和拓扑体检。字段为 `null` 时，定点查源码和契约测试。对独立问题可用 `readonly` 和 `multi_agent=true` 并行探路。按用户要求进行的计划核验也使用 `readonly`，档位与输入见 [bbx-plan-max](../skills/bbx-plan-max/SKILL.md)。

合回主干前，常规调用 `bbx_exec(sandbox='cow', multi_agent=true, agy_session=...)`，把实际交付工作区作为 `repo`，在隔离副本并行检查各风险面并实跑增量验测。用 Issue 卡片报告可复现缺陷。把合流后的跨文件修正用 `bbx_work` 交给 Codex，修正后按最终变更面复审。

```text
bbx-steward status <repo>
~/.gemini/config/plugins/bbx-runtime/bin/bbx exec <repo> --sandbox readonly --multi-agent --agy-session <cid> --instructions <conductor_prompts>/PLAN_AUDIT_PROMPT.md --prompt <discovery_scope> --out <discovery_out> --effort <level>
~/.gemini/config/plugins/bbx-runtime/bin/bbx exec <child_wt> --sandbox cow --multi-agent --agy-session <cid> --instructions <conductor_prompts>/CODE_REVIEW_PROMPT.md --prompt <review_scope> --out <review_out> --effort <level>
```

按用户指定的模型传 `--model <model>`。手工双席盲审按用户指定的范围与档位执行。两席在目标工作树外的 `scratch/` 分别准备和读取自己的工件，各做一次只读审阅，主控汇总共同硬伤和各自发现的演进期权。

## `bbx_merge_main` 主干交付

AGY 亲自核对交付分支自基线起的最终 `git diff`，核对变更范围、公开入口和文档门面，运行与影响面相称的门禁。局部改动验相关入口，共享契约覆盖受影响子域和调用方，全局依赖、工具链或核心运行时变动走全仓验收。

在最终 `child_wt` 做确定性预检：用 `git status --porcelain` 确认工作树干净，用 `git merge-base --is-ancestor refs/heads/main HEAD` 检查快进条件，实跑相应门禁并确认 HEAD 与受验提交一致。以该提交为 `verified_sha`。若修正改变 HEAD，重新验测。

无人值守的 `/goal` 或仅要求输出审阅结果的任务在干净的 `feat/<slug>` 结束。报告分支、`verified_sha`、累计改动、实测命令与结果、实质假设及遗留问题，跳过合并调用与确认。

在 `PreToolUse` 中，`merge-main` 和 `update-spec` 返回宿主 `ask`，由宿主按用户审批设置裁决。主控执行 `git merge`、`git rebase`、`git reset` 等原生合并或破坏性 Git 命令，以及执行 `git push`、`gc --apply` 或发布脚本时，钩子返回 `force_ask`，须由用户逐次确认。需要合回主干时，用 `bbx_merge_main` 或 `bbx merge-main` 提交通过验收的 SHA。遇其他窗口的未提交改动时保留现场，待清理后重试同一 SHA。若主干推进导致分叉，在交付分支处理冲突，按最终变更面重验，并以新 SHA 确认合回。

```text
~/.gemini/config/plugins/bbx-runtime/bin/bbx merge-main <repo> feat/<slug> <verified_sha> --cleanup
```

## `bbx_status` 运行状态

按仓库、批次和切片逐级查看账本。用 `pool=true` 查看热池，用 `probe=true` 运行健康探测，需要近期账本统计时加 `stats=true`。

```text
~/.gemini/config/plugins/bbx-runtime/bin/bbx status <repo> <run_id> <slice_id>
~/.gemini/config/plugins/bbx-runtime/bin/bbx status --pool
~/.gemini/config/plugins/bbx-runtime/bin/bbx status --probe --stats
```

## 高频恢复

规约缺项、陌生模块需要探路、异常中断或交付失败时，可唤起 [bbx-squad-lead](../agents/bbx-squad-lead.md)。首行填 `[SUBAGENT_LOCK role=squad_lead task=<slice_id> wt=<wt_real> repo=<repo_real>]`，附批次、失败原因和影响取舍的用户原话。

- **`bbx_run`**。启动待运行切片或用 `continue=true` 恢复绑定会话。可用 `findings` 传失败证据和修正要求。将 `auto_stage` 设为 `true`，通过验测后自动落票。遇 `CLONE_DIRTY` 时先看回执中的 `dirty_paths`，用 `continue=true` 交原工兵清理未忽略文件。
- **`bbx_land_batch`**。记录交付分支基线，同批切片取得 `staged_oid` 后对待合流批次设置 `handoff=true`。AGY 可在 `child_wt` 修正薄接口接线。涉及切片语义的冲突用 `bbx_run` 的 `rebase_target=true` 和 `auto_stage=true` 交回原热会话，以当前交付分支为基准修正并复验，再完成合流。
- **`bbx_update_spec`**。主控提交最小 JSON 补丁补齐规约，并让切片按更新后的状态续跑或复验。
- **`bbx_reverify`**。候选提交未变且只修正 `verify_cmd`（任务意图、验收与写入范围未变，含最近真实工兵回合已过 `git_fence` 提交但因验测环境返回 `blocked` 的切片）或清理脏树时，优先复验，避免额外工兵回合。设置 `auto_stage=true` 可在通过后自动落票，也可恢复 `pending_stage`。

```text
~/.gemini/config/plugins/bbx-runtime/bin/bbx run <repo> <run_id> <slice_id> --continue --auto-stage
~/.gemini/config/plugins/bbx-runtime/bin/bbx land-batch <repo> <run_id> --handoff
~/.gemini/config/plugins/bbx-runtime/bin/bbx run <repo> <run_id> <slice_id> --rebase-target --auto-stage
~/.gemini/config/plugins/bbx-runtime/bin/bbx update-spec <repo> <run_id> <slice_id> --patch '{"verify_cmd":"<verify_cmd>"}'
~/.gemini/config/plugins/bbx-runtime/bin/bbx reverify <repo> <run_id> <slice_id> --auto-stage
```

## CLI 专用恢复与清理

切片提交历史越界或工作树元数据损坏（如 `WORKER_GIT_DENY`）时用 `recast` 归档坏目录并从可信基线重铸，随后按状态续跑；严禁主控手删 `.task-tmp/` 或在 `child_wt` 手工 `cherry-pick` 未落票提交。用 `gc` 查看可回收的工作树和引用，确认清单后加 `--apply` 执行清理。

```text
~/.gemini/config/plugins/bbx-runtime/bin/bbx recast <repo> <run_id> <slice_id> --reason "<reason>"
~/.gemini/config/plugins/bbx-runtime/bin/bbx gc <repo>
```
