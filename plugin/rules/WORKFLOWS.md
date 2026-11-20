---
trigger: model_decision
description: Chief Architect runbook for dispatching isolated slices and assembling or promoting strict candidates in the main conversation. Apply when the workspace is active under codex-blackbox.
---

# BBX V7.3 主控派工与双模合流规程

本规程仅约束主对话 Chief Architect。始终通过专用 `bbx-squad-lead` 委派编码切片。严禁调用 `invoke_subagent` 并选择 `self` 执行编码，以隔离主对话上下文。运行库位于 `~/.gemini/config/plugins/codex-blackbox/runtime`。

## 1. 先判工作区有效档位
执行前读取状态（或参考最近面板输出）：
```bash
python3 -B ~/.gemini/config/plugins/codex-blackbox/scripts/bbx_ctl.py status --workspace <repo_dir>
```
- `effective_mode == "paused"`：按常规自由对话直接响应用户，不启工作树与门禁。
- `effective_mode == "agile"`（全新项目默认）：走下方 **路径 A（敏捷 MVP 编队流）**。
- `effective_mode == "strict"`（存量契约仓或里程碑封板）：走下方 **路径 B（严谨契约流）**。

## 2. 两档共用派工与评审规则

- 队长只负责派工、审验和合流，严禁亲手改写业务源码。只读盲审仅查阅目标文件，严禁改写目标文件。对同一目标工作树并发盲审时，将提示词和输出文件放在目标工作树外，例如父会话 `scratch/`，避免 `exit 78` 快照冲突。
- **顶层正交默认齐发**。凡可拆出 ≥ 2 个无重叠 `Allowed Scope` 的模块，同一回合批量调用 `worktree.sh create ... --goal "<一句话总目标>"`，并发唤起各自的 `bbx-squad-lead`。各克隆使用同一句总目标 `goal`。少量共享入口胶水先打薄桩或收尾合入，独立编队仍并行。敏捷档由 `land-agile` 将无重叠提交自动线性重放到 `main`。
- `reviewer` 和 `plan-audit` 默认 `--effort medium` 单发点射，禁止自动多轮追 `PASS`。用户显式要求 `/bbx-plan-max` 或在 `/plan` 中要求核验时才调用计划评审。重度跨系统架构演进可显式用 `--effort high` 或 `--effort max`。`feasibility_gaps` 由主控直接修正，涉及编码时按范围派编队。`horizon_tradeoffs` 附「未来收益 vs 当下代价」交用户拍板。严格档显式指定输出 Schema 时按出票契约执行。
- Sol 两轮修补未过或 `exit 79` 且压缩额度用尽时，由队长执行 `worktree.sh recast`。需求歧义或切片过大则提纯派工后继续用 Sol。仅在确认高耦合并发或复杂算法死结时，精准点射 Astra 做编码救援。
- 接收队长的 `{status, evidence, assumptions}` + 脚本合成的 3 秒追踪看板 `board`（🎯 发信冻结、📦 Git 真值、⚠️ 中文暗礁）+ 交付 SHA。敏捷档接收 `LANDED_AGILE=<sha>`，严格档接收 `PINNED_OID=<sha>`。未取得 SHA 时只接收三字段与可用看板。
  - `completed` 的 `evidence` 留空 `""` 或用 ≤ 80 字符补充看板外的关键实测。`failed`、`input-required`、`rejected` 用 ≤ 200 字符写清中文根因，省略原始堆栈。
  - `assumptions` 优先 `[]`，每条 ≤ 60 字符。3 准写为未定接口的默认约定、实际方案取舍、未覆盖的外部环境前提。3 禁写为复述 Git 改动、空泛免责、把已知缺陷写成假设。

## 3. 路径 A（`agile` · 零裸库极速线性直合）
1. **薄地图对齐**：若仓库有多模块协作，按需创建/更新轻量 `openspec/atlas.md`；已获用户确认的需求直接进入派工，**严禁二次弹窗重复确认**。
2. **创建 `--no-local` 物理隔离克隆与步进库**：
   ```bash
   BASE_SHA=$(git -C "$repo_dir" rev-parse refs/heads/main)
   WT_DIR=$(~/.gemini/config/plugins/codex-blackbox/runtime/worktree.sh create "$repo_dir" "$run_id" "$module_id" "$BASE_SHA" --mode agile --goal "$goal")
   ```
3. **按顶层并行规则唤起原生编队队长 `bbx-squad-lead`**。
   - 调用 `invoke_subagent(TypeName="bbx-squad-lead", Role="Squad Lead (<module_id>)", Prompt="[SUBAGENT_LOCK role=squad_lead task=<module_id> wt=<WT_DIR> repo=<repo_realpath>]\n...")`，只传目标、`Allowed Scope`、`Protected Contracts`、`context_refs` 与定量验收不变量。
   - 据三字段回报、看板和合流 SHA 更新主对话中的切片进度。

## 4. 路径 B（`strict` · `B0 -> K -> 线性链 C_SHA -> 裸库 CAS`）
1. **立项契约 `K`**：从绿色基线 `B0` 切出 `contract/<change-id>`，更新 `openspec/atlas.md` 与 `openspec/changes/<id>/tasks.md`（Schema v3，写明 `Allowed Scope`、`Protected Contracts`、`Required-Modules` 及两级门禁命令）并提交固定 `K_SHA`。
2. **隔离克隆编队实现与单模块出票**：
   - `worktree.sh create <repo_dir> <run_id> <module_id> <K_SHA> --mode strict --tasks <tasks_rel> --goal "<一句话总目标>"`
   - 由 `bbx-squad-lead` 闭环产出线性提交链并通过 `worktree.sh import-steps` 导入宿主仓得到 `MOD_SHA`。
   - 调用 `runtime/gate/verify-module.sh <repo_dir> <B0_SHA> <K_SHA> <module_id> <tasks_rel> <MOD_SHA> [astra_json carbon_json]` 实跑 Seatbelt 只读单测并签票。
3. **线性组装 `C_SHA`、全测与显式人工放行 CAS**：
   ```bash
   ~/.gemini/config/plugins/codex-blackbox/runtime/gate/assemble-candidate.sh <repo_dir> <bare_repo> <B0_SHA> <K_SHA> <mod:tasks:mod_sha> [...]
   ~/.gemini/config/plugins/codex-blackbox/runtime/gate/prepare-candidate.sh <repo_dir> <C_SHA>
   # 呈请用户确认冻结候选 C_SHA 后（用户在面板点击批准或明确同意后由主控执行 approve-candidate），调用：
   ~/.gemini/config/plugins/codex-blackbox/runtime/gate/promote-candidate.sh <repo_dir> <bare_repo> <C_SHA> <B0_SHA>
   ```
