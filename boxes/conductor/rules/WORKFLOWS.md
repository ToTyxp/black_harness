---
trigger: model_decision
description: BBX 隔离编队、异常恢复、验测交付与审查手册。
---

# BBX 派工与合流手册

示例中的运行时入口为 `~/.gemini/config/plugins/bbx-runtime/bin/bbx`。若设置了 `BBX_RUNTIME_BIN`，以该变量所指的可执行文件替换示例入口。替换参数占位符并对实际文件路径加引号。示例中的提示词路径指向已安装的 `bbx-conductor/prompts/`。

## 授权与隔离

以宿主原生计划 `Proceed` 或用户明确开工指令作为首锚点。获批的编队计划直接调用 `batch-init` 冻结批次并进入并发派工，无需在开工后再做重复提问。若未走计划或从原地修改临时升级为编队，启动前先用不带 `(Recommended)` 的选项请用户确认编队范围。

文档、配置与常规小改在当前工作区完成。多窗口避让可按需使用 `child-create`。`batch-init` 创建或复用子工作区。核心实现模块互不重叠时，直接冻结切片，省去手工预提交共享契约骨架。多个切片依赖同一处契约变更时，先在子工作区确定并提交共用接口，再冻结切片。

```text
~/.gemini/config/plugins/bbx-runtime/bin/bbx child-create <repo> feat/<slug>
~/.gemini/config/plugins/bbx-runtime/bin/bbx batch-init <repo> --branch feat/<slug> --goal "<goal>" --slices-file <slices_file>
```

## 冻结切片与并发直发

按核心实现模块划分垂直切片。每片写清意图、目标、`scope.allowed`、`scope.protected`、`context_refs`、验收条件和可执行的 `verify_cmd`。以运行时返回的 `run_id` 和切片标识为准。用 `run-batch --auto-stage` 乐观并发派工，运行时检查提交围栏并实跑冻结验测，通过后自动落票。

单个切片有多种实现方向且结果分歧风险较高时，用 `run --race` 并行尝试。参数接受 1 至 3，1 为单路执行。各候选使用同一切片规约与验测，运行时落票一份通过的候选。

```text
~/.gemini/config/plugins/bbx-runtime/bin/bbx run-batch <repo> <run_id> --auto-stage
~/.gemini/config/plugins/bbx-runtime/bin/bbx run <repo> <run_id> <slice_id> --race 2 --auto-stage
```

## 按需接盘

按运行时记录定位异常。仅在规约缺项、陌生模块需要探路、异常中断或交付失败时唤起 [bbx-squad-lead](../agents/bbx-squad-lead.md)。首行填写锁定信息 `[SUBAGENT_LOCK role=squad_lead task=<slice_id> wt=<wt_real> repo=<repo_real>]`，后续交接批次、失败原因及影响取舍的用户原话。主控经用户确认更新规约后，队长按当前状态恢复。候选提交不变且只修验测命令或清理脏树时优先复验。

```text
~/.gemini/config/plugins/bbx-runtime/bin/bbx status <repo> <run_id> <slice_id>
~/.gemini/config/plugins/bbx-runtime/bin/bbx status --pool
~/.gemini/config/plugins/bbx-runtime/bin/bbx probe --stats
~/.gemini/config/plugins/bbx-runtime/bin/bbx update-spec <repo> <run_id> <slice_id> --patch '<spec_patch_json>'
~/.gemini/config/plugins/bbx-runtime/bin/bbx reverify <repo> <run_id> <slice_id> --auto-stage
```

## 整批合流与主干确认

1. 同批切片全部取得 `staged_oid` 后调用 `land-batch --handoff`。合流前记录子分支基线。出现冲突时，主控在 `child_wt` 处理导入、注册等薄接线冲突。涉及行为、数据不变量或跨模块语义的冲突交回原切片，由 `run --rebase-target --auto-stage` 在原热会话中以当前子分支为基准修正并复验落票，再完成合流。
2. 在子工作区审查自基线起的差异。公开入口和架构变动时同步对应门面。局部改动运行相关门禁和测试，共享契约改动覆盖实际受影响的子域和调用方。全局依赖、工具链、测试框架、核心运行时或影响面无法收敛时走全仓验收。高风险批次加一次隔离代码审查。
3. 总结改动与实测并核对主干漂移。以通过验收的子分支 HEAD 为 `verified_sha`。运行时对 `merge-main` 返回宿主 `force_ask`，在该尾锚点由用户确认快进。遇到其他窗口的未提交改动时保留现场，待清理后重试同一 SHA。主干推进导致分叉时，在已合流子分支解决冲突，按最终变更面重验，并用新的 SHA 走尾锚点。

```text
~/.gemini/config/plugins/bbx-runtime/bin/bbx land-batch <repo> <run_id> --handoff
~/.gemini/config/plugins/bbx-runtime/bin/bbx run <repo> <run_id> <slice_id> --rebase-target --auto-stage
~/.gemini/config/plugins/bbx-runtime/bin/bbx merge-main <repo> feat/<slug> <verified_sha> --cleanup
```

## 只读探路、计划核验与代码审查

探查陌生模块时，先查 `bbx-steward status <repo>`，读取该仓库条目的 `atlas_audit_path` 以定位当前版本的接口签名、源码位置和拓扑体检。字段为 `null` 时，从所需源码与契约测试定点确认。需要并行探索时，用 `exec --sandbox readonly --multi-agent`，在提示词中写清探查问题与期望证据。

代码审查在 `cow` 隔离副本内实跑增量验证，整批审查传实际子工作区。用 `--multi-agent` 分查独立风险面。计划核验在 `readonly` 模式按用户授权执行，档位与输入见 [bbx-plan-max](../skills/bbx-plan-max/SKILL.md)。每席运行一次。代码审查用 Issue 卡片报告实证缺陷，计划核验用 `feasibility_gaps` 和 `horizon_tradeoffs` 回报。明确锁定的产品决策及演进期权由用户拍板。

```text
bbx-steward status <repo>
~/.gemini/config/plugins/bbx-runtime/bin/bbx exec <repo> --sandbox readonly --multi-agent --instructions <conductor_prompts>/PLAN_AUDIT_PROMPT.md --prompt <discovery_scope> --out <discovery_out> --effort <level>
~/.gemini/config/plugins/bbx-runtime/bin/bbx exec <repo> --sandbox cow --multi-agent --instructions <conductor_prompts>/CODE_REVIEW_PROMPT.md --prompt <review_scope> --out <review_out> --effort <level>
~/.gemini/config/plugins/bbx-runtime/bin/bbx exec <repo> --sandbox readonly --instructions <conductor_prompts>/PLAN_AUDIT_PROMPT.md --prompt <plan> --out <audit_out> --effort <level>
```

按用户指定的模型使用 `--model <model>`。手工双席盲审由用户显式触发并确认范围与档位，两席在目标工作树外的 `scratch/` 分别准备与读取自己的工件，按同一范围独立只读审阅。主控汇总共同硬伤和独立的演进期权。
