---
description: "判断分支能否交付或合入时，核对树干审查范围、门禁失败归因与归档证据的新鲜度。"
kind: "architecture-domain"
---
# 树干审查与分支交付

- Domain: review-delivery
- Owns: `boxes/review_engine/`
- Contracts: `contracts/ports/review_contract.py`, `contracts/policies/review_policy.py`

## 1. 边界与职责

- `review_engine` 独占前置硬检、模式选择、信封构造和报告裁决。`ReviewPort.run_review` 接收 `ReviewRequest`，返回含回执和退出码的 `ReviewOutcome`。引擎不直接操作 Git、不写分支状态。
- OCC 通过 `WorktreeOccPort` 冻结快照、提供 CoW 检出、运行门禁并归档报告。守卫校验路径与命令，运行器执行模型回合，账本记录用量。`bbx_exec` 可用 `readonly` 探路或 `cow` 排障，凭 `repo_head_sha` 核对提交，结果不授予合入资格。

## 2. 核心流与接缝

1. `bbx_review` 仅面向树干。OCC 开审、引擎接收 `BranchReviewSnapshot` 和 OCC 归档均要求 `base_ref == refs/heads/main`。Plan 子支开审报 `SUBBRANCH_REVIEW_DISALLOWED`，不建 CoW 检出、不跑门禁、不调用模型、不归档。
2. OCC 核验 `child_wt` 洁净，固定实例、契约版本、HEAD 与基准。`preflight` 对完整差异检查分支与附加 `protect` 并集、元数据路径和冲突标记，命中即阻断。行尾空白与复杂度热点仅提示。
3. 宿主在隔离检出中执行冻结的 `gate`。失败报 `REVIEW_GATE_FAILED`，按日志命中的仓库路径与子支改动文件交集归因，保留多支命中或无法归因的事实。不重跑、不调用模型、不归档、不扣轮次。
4. 门禁通过后，引擎按快照和最近归档选择下表中的模式。需要模型时，`ReviewEnvelope` 携带 `objective`、`scope.diff_range`、变更文件和 `preflight_checks`。审查器读根 `AGENTS.md`、一手计划和引用的 `prior_review`，不预填成果总结。全量门禁通过后按信封禁止重复验测。

| 模式 | 适用证据与审查范围 |
| --- | --- |
| `trunk_final` | 对照父计划原件，无计划时对照冻结的 `branch_goal`，逐项核验树干直提、子支与委派成果、跨支接缝、假设、待办及无人认领项。首次送审、目标变更或复用证据不足均走全审。非空 `focus` 补充现场关注点并阻止跳过模型，不改变比较范围。 |
| `incremental` | 冻结目标、版本与计划摘要一致，前次受审 SHA 是当前祖先，审查与合流链连续且全审覆盖全部落点时，复核前次问题和 `prior_reviewed_sha..HEAD` 增量。即使落点 SHA 相同，新增合流也须全审。 |
| `gate_only_skip` | 整树全审与最近裁决均通过且意图对齐，无遗留阻断、新关注点或额外保护，运行时证明本次仅零交集同步 `main` 时才可省去模型。仍须在 CoW 检出通过冻结的全量门禁，沿用待办并记录刷新依据。 |

## 3. 状态与不变式

- 仅复用同实例最近归档，禁止越过不利记录挑选历史报告。`PASS` 要求 `issues` 为空，`ISSUES_FOUND` 要求有阻断项。`intent_aligned` 独立判定，假设与待办分别写入 `assumptions` 和 `open_items`。报告不合规报 `INVALID_REVIEW_REPORT`。
- 开审、归档和合入均须零开放租约。归档时 OCC 复核实例、版本、两端 SHA、计划摘要、审查历史与合流事实，拒绝过期写入。报告按实例与轮次在树外只读归档。发布回执的 `summary` 取归档报告的 `problem_summary`。审查回执顶层与归档的 `gate_evidence.review_times` 分别用 `preflight_gate_ms` 和 `review_llm_ms` 记录门禁执行与模型回合耗时，`gate_only_skip` 的模型耗时为 0。仅基准漂移不扣修复轮次，单批与分支累计额度见 `repair_budget`。
- `lead` 按 `base_ref` 验收。Plan 子支与委派支须核对实例、版本、零租约、工作树洁净、冻结的仓库快速检查与聚焦单测绿灯及 `verified_sha == HEAD`。子支合流记录 Git 事实，仍由树干统一审查。
- `bbx_status` 按版本、HEAD 和基准判定新鲜度。树干交卷与合入 `main` 须工作树洁净、`FRESH`、`PASS`、`intent_aligned == true` 且 `reviewed_sha == verified_sha == HEAD`。`bbx_merge_main` 锁外等待人工确认，锁内复核快进条件。同步用 `git merge --no-edit <base>`，上游触及保护项时交回主控。

## 4. 策略与门禁归因

- PAP 为 [review-policy.json](../../review-policy.json) 与 [review_policy.py](../../contracts/policies/review_policy.py)。PIP 提供快照、门禁和历史报告，PDP 由审查引擎按 `preflight`、`modes` 和 `report_schema` 裁决，PEP 通过 OCC 归档与合入检查执行，按审查回执追溯。
- `check_review_ssot.py` 核对模式、模板与信封归属。契约测试见[审查引擎、快照与归档](../../tests/suites.json#review-engine)和[分支合入](../../tests/suites.json#occ-plan-tree)。
