---
name: bbx-plan-max
description: >-
  当用户输入 /bbx-plan-max，或在 /plan 模式明确要求 Astra 核验计划时激活。按用户指定或主控自适应选定的档位做一次只读双栏评审。
---

# BBX V8.0 Astra 单发计划核验（`/bbx-plan-max`）

仅在用户显式触发时执行一次只读核验。禁止自动多轮追 `PASS`。

用户显式指定 `low`、`medium`、`high`、`xhigh` 或 `max` 时按该档执行。未指定时，主控按模块规模、跨模块耦合度与风险面自动选档。启动时用一句话告知所选档位及原因，无需追问。

- `low` 用于边界清晰的单文件、文档或配置微改。
- `medium` 用于契约稳定的常规 1~2 个模块开发。
- `high` 用于跨多编队并行切片、公开接口或状态结构演进。
- `xhigh` 用于高风险并发锁竞态、沙箱隔离边界、底层协议或复杂核心算法重构。
- `max` 用于极端全域重构。

立方案前优先做减法，先看删减冗余或收敛边界能否替代叠加补丁。含非主流或减法取舍时，在计划开头用简明自然语言写清「为什么这样定、明确不做什么」，随 `/bbx-plan-max` 的计划工件一并传入核验，避免按常规先验拉回。

调用时显式传 `--effort <level>`，将 `<level>` 替换为选定档位。底层 `codex-bridge.sh` 省略 `--effort` 时仍沿用原默认值。

```text
~/.gemini/config/plugins/codex-blackbox/runtime/codex-bridge.sh run-plan-audit "$repo_dir" "$plan_artifact_path" "$audit_out_file" --effort <level>
```

- 🔴 `feasibility_gaps` 由主控直接修正计划中的硬伤。
- 🔵 `horizon_tradeoffs` 附「未来收益 vs 当下代价」简明呈交用户拍板，只有获用户采纳的期权才纳入计划。

## 核验后派工

写计划工件时开启 `RequestFeedback: true`。核验与计划修订完成后，必须先停手呈报结论，等待用户明确放行（如点击 `Proceed` 或明确下达开工指令），获准后才能建子工作区并派工。即使没有 `horizon_tradeoffs`，或已修完 `feasibility_gaps`，仍须等待用户明确放行。

- 获准后，依 `WORKFLOWS.md` 先用 `worktree.sh child-create` 建独立子工作区。计划能拆出 ≥ 2 个无重叠 `Allowed Scope` 时，正交默认齐发。同一回合批量 `worktree.sh create ... --goal "<一句话总目标>"` 并并发唤起 `bbx-squad-lead`，各孙克隆用 `--target-branch` 指定子分支。共享入口胶水先打薄桩或整批合入后收尾。队长默认用 `stage-agile` 暂存，目标子分支指针保持原位。独立单切片兼容 `land-agile` 直合。
- 主控接收 `{status, evidence, assumptions}` + 脚本合成的 3 秒追踪看板 `board`（🎯 发信冻结、📦 Git 真值、⚠️ 中文暗礁）+ 交付 SHA。暂存为 `STAGED_AGILE=<sha>`，单切片直合为 `LANDED_AGILE=<sha>`，受控导入步进链为 `PINNED_OID=<sha>`。未取得 SHA 时仅回三字段与可用看板。
- 同一 `run_id` 与 `child_base_sha` 的本批子智能体未全部交卷收回前，主控严禁提前合流、直接改写子分支或执行 `git rebase main`。本批子智能体全部交卷收回并拿到各自的 `STAGED_AGILE=<sha>` 后，主控调用 1 次 `worktree.sh land-batch <repo> feat/<slug> --run-id <run_id> --cleanup`，将全批无重叠提交一次性原子合入子分支并同步子工作区，禁推 `main`。
- `completed` 的 `evidence` 留空 `""` 或用简短一句补充看板外的关键实测。`failed`、`input-required`、`rejected` 用简明中文直指真根因，严禁附带原始堆栈。
- `assumptions` 无实质暗礁或替代建议时填 `[]`。遇到未定接口或极端边界的默认行为、同过测试的方案或依赖取舍、未覆盖的外部环境或未测盲区，以及现场发现但受 `scope` 或保护契约限制未直接改动的更简或非主流替代解法，必须如实记录。每条用一两句直白短话写清结论与依据。禁长篇大论、复述 Git 改动或代码和测试已明写的事实、空泛免责或常识性环境前提。已知缺陷和本应报 `input-required` 的上游真冲突不得写成假设。队长原样上报主控收口审阅。
- Sol 两轮修补未过或 `exit 79` 且压缩额度用尽时执行 `worktree.sh recast`。需求歧义或切片过大则提纯派工后继续用 Sol。仅在确认高耦合并发或复杂算法死结时，精准点射 Astra 做编码救援。
- **合并前直白总结**：子工作区全仓单测/E2E 与活文档对账通过后，请求用户确认合回 `main` 之前，必须先在聊天正文用直白短条目讲清「本轮干了什么事、清理了什么包袱、实测结果如何」（保留宿主原生自然提问，不打冗余对比表格、不只甩文档链接），获批后再调 `worktree.sh child-merge` 快进合入主干。
- 收口验收期间全局 `main` 不加锁，支持多窗口独立并行交付。若收口验收时发现另一窗口已推进 `main`，或 `child-merge` 因主干推进拒绝快进，整批合入子分支后统一在子工作区 `git rebase main`，重跑全测与漂移对账，直白总结本轮干了什么事和实测结果，再请求用户确认新的 `verified_sha`。
