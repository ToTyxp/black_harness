---
name: bbx-plan-max
description: >-
  当用户输入 /bbx-plan-max，或在 /plan 模式明确要求 Astra 核验计划时激活。按用户指定或主控自适应选定的档位做一次只读双栏评审。
---

# BBX V9.0 Astra 单发计划核验（`/bbx-plan-max`）

仅在用户显式触发时执行一次只读核验。禁止自动多轮追 `PASS`。

用户显式指定 `low`、`medium`、`high`、`xhigh` 或 `max` 时按该档执行。未指定时，主控按模块规模、跨模块耦合度与风险面自动选档。启动时用一句话告知所选档位及原因，无需追问。

- `low` 用于边界清晰的单文件、文档或配置微改。
- `medium` 用于契约稳定的常规模块开发。
- `high` 用于跨模块并行切片、公开接口或状态结构演进。
- `xhigh` 用于高风险并发锁竞态、沙箱隔离、底层协议或核心算法重构。
- `max` 用于极端全域重构。

立方案前优先做减法，判断删减冗余或收敛边界能否解决问题。有减法或非主流取舍时，在计划开头用自然语言讲清选择、原因和边界，随计划一并传入。调用时显式传选定的 `--effort <level>`。

```text
python3 -B ~/.gemini/config/plugins/codex-blackbox/runtime/bbx.py review <repo> --mode plan-audit --prompt <plan> --out <out> --effort <level>
```

- 🔴 `feasibility_gaps` 由主控在计划中修正。
- 🔵 `horizon_tradeoffs` 附未来收益和当下代价交用户拍板，获采纳后纳入计划。

## 核验后派工

`/grill-me`、`/plan`、`/bbx-plan-max` 默认属于只读规划态。写计划工件时开启 `RequestFeedback: true`。核验与计划修订完成后，先呈报结论并等待用户明确放行（点击 `Proceed` 或明确下达开工指令），才能建子工作区、改代码或派工。回答完提问、认可设计方向、修完 `feasibility_gaps` 或没有 `horizon_tradeoffs` 时仍须明确放行。

按 `WORKFLOWS.md` 分车道执行：若获批计划属于主控原地直改，直接在当前工作区落盘并按规则收尾（不建子工作区）；若获批计划需派 Codex 隔离编队，则执行 V9.0 OCC 流程（`Proceed` 免去重复询问是否启动编队，切片与 `verify_cmd` 的一次 `ask` 批准契约仍适用）。

1. 需要预提交共享接口薄骨架（或按需零切片避让）时先用 `bbx.py child-create` 建独立子工作区；若切片已定且无须预提交骨架，按无重叠的写入范围组织切片，由用户通过一次 `ask` 批准切片与 `verify_cmd`，再直接调用一次 `bbx.py batch-init` 自动创建或复用子工作区并冻结批次。
2. 每片后台并发执行 `bbx.py run --auto-stage`，全程自动 `allow`。引擎先过 `git_fence` 再经 `sandbox-exec` 实跑冻结的验测命令，实测通过自动落票并清理。仅在 `SPEC_INCOMPLETE`、陌生模块需探路、异常中断、门禁或验测失败时唤 `bbx-squad-lead`。
3. 全批取得 `staged_oid` 后调用一次 `bbx.py land-batch`。依 `WORKFLOWS.md` 的合流规则审全局 diff、清理冗余，再按变更面做相称验收并核对主干漂移。
4. 在聊天正文直白总结改动、清理内容与实测结果，再请用户确认 `verified_sha`，获批后调用 `bbx.py merge-main` 快进合回主干。

`/learn` 和会话纠偏先记入工作区本地 `LEARNINGS.md`，与 `TODO.md`、`IDEAS.md` 一起用 `.git/info/exclude` 隔离，平时按需读取。获用户明确授权才提炼合入项目根 `AGENTS.md` 或更新规则，合入后清理已吸收条目。细则见 `GEMINI.md`。
