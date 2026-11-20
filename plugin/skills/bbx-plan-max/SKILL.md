---
name: bbx-plan-max
description: >-
  当用户输入 /bbx-plan-max，或在 /plan 模式明确要求 Astra 核验计划时激活。默认以 medium 做一次只读双栏评审，重度跨系统架构演进可显式提高档位。
---

# BBX V8.0 Astra 单发计划核验（`/bbx-plan-max`）

仅在用户显式触发时运行。日常核验用 `--effort medium` 单发点射。仅重度跨系统架构演进按需显式传 `--effort high` 或 `--effort max`。禁止自动多轮追 `PASS`。

```bash
~/.gemini/config/plugins/codex-blackbox/runtime/codex-bridge.sh run-plan-audit "$repo_dir" "$plan_artifact_path" "$audit_out_file" --effort medium
```

- 🔴 `feasibility_gaps` 由主控直接修正计划中的硬伤。
- 🔵 `horizon_tradeoffs` 附「未来收益 vs 当下代价」简明呈交用户拍板，只有获用户采纳的期权才纳入计划。

## 核验后派工

- 依 `WORKFLOWS.md` 先用 `worktree.sh child-create` 建独立子工作区。用户确认的计划能拆出 ≥ 2 个无重叠 `Allowed Scope` 时，正交默认齐发。同一回合批量 `worktree.sh create ... --goal "<一句话总目标>"` 并并发唤起 `bbx-squad-lead`，各孙克隆用 `--target-branch` 指定子分支。共享入口胶水先打薄桩或收尾合入。`land-agile` 自动线性重放无重叠提交到目标子分支。
- 主控接收 `{status, evidence, assumptions}` + 脚本合成的 3 秒追踪看板 `board`（🎯 发信冻结、📦 Git 真值、⚠️ 中文暗礁）+ 交付 SHA。合流为 `LANDED_AGILE=<sha>`，受控导入步进链为 `PINNED_OID=<sha>`。未取得 SHA 时仅回三字段与可用看板。
- `completed` 的 `evidence` 留空 `""` 或用 ≤ 80 字符补充看板外的实测。`failed`、`input-required`、`rejected` 用 ≤ 200 字符写中文根因，省略原始堆栈。`assumptions` 优先 `[]`，每条 ≤ 60 字符。3 准写为未定接口的默认约定、实际方案取舍、未覆盖的外部环境前提。3 禁写为复述 Git 改动、空泛免责、把已知缺陷写成假设。
- Sol 两轮修补未过或 `exit 79` 且压缩额度用尽时执行 `worktree.sh recast`。需求歧义或切片过大则提纯派工后继续用 Sol。仅在确认高耦合并发或复杂算法死结时，精准点射 Astra 做编码救援。
- **合并前直白总结**：子工作区全仓单测/E2E 与活文档对账通过后，请求用户确认合回 `main` 之前，必须先在聊天正文用直白短条目讲清「本轮干了什么事、清理了什么包袱、实测结果如何」（保留宿主原生自然提问，不打冗余对比表格、不只甩文档链接），获批后再调 `worktree.sh child-merge` 快进合入主干。
