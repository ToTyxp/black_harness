---
trigger: model_decision
description: Chief Architect runbook for dispatching isolated slices and assembling or promoting strict candidates in the main conversation. Apply when the workspace is active under codex-blackbox.
---

# BBX V7.1 主控派工与双模合流规程

本规程仅约束主对话 Chief Architect。始终通过专用 `bbx-squad-lead` 委派编码切片。严禁调用 `invoke_subagent` 并选择 `self` 执行编码，以隔离主对话上下文。运行库位于 `~/.gemini/config/plugins/codex-blackbox/runtime`。

## 1. 先判工作区有效档位
执行前读取状态（或参考最近面板输出）：
```bash
python3 -B ~/.gemini/config/plugins/codex-blackbox/scripts/bbx_ctl.py status --workspace <repo_dir>
```
- `effective_mode == "paused"`：按常规自由对话直接响应用户，不启工作树与门禁。
- `effective_mode == "agile"`（全新项目默认）：走下方 **路径 A（敏捷 MVP 编队流）**。
- `effective_mode == "strict"`（存量契约仓或里程碑封板）：走下方 **路径 B（严谨契约流）**。

## 2. 路径 A：敏捷 MVP 编队流（`agile` · 零裸库极速线性直合）
1. **薄地图对齐**：若仓库有多模块协作，按需创建/更新轻量 `openspec/atlas.md`；已获用户确认的需求直接进入派工，**严禁二次弹窗重复确认**。
2. **创建 `--no-local` 物理隔离克隆与步进库**：
   ```bash
   BASE_SHA=$(git -C <repo_dir> rev-parse refs/heads/main)
   WT_DIR=$(~/.gemini/config/plugins/codex-blackbox/runtime/worktree.sh create <repo_dir> <run_id> <module_id> "$BASE_SHA" --mode agile)
   ```
3. **唤起原生编队队长子代理 `bbx-squad-lead`**（支持多独立目录模块并行唤起多支编队）：
   - 调用 `invoke_subagent(TypeName="bbx-squad-lead", Role="Squad Lead (<module_id>)", Prompt="[SUBAGENT_LOCK role=squad_lead task=<module_id> wt=<WT_DIR> repo=<repo_realpath>]\n...")`，只传目标、`Allowed Scope`、`Protected Contracts`、`context_refs` 与定量验收不变量。
   - 接收队长回报的交付状态、验证和合流 SHA，据此更新主对话中的切片进度。

## 3. 路径 B：严谨契约封板流（`strict` · `B0 -> K -> 线性链 C_SHA -> 裸库 CAS`）
1. **立项契约 `K`**：从绿色基线 `B0` 切出 `contract/<change-id>`，更新 `openspec/atlas.md` 与 `openspec/changes/<id>/tasks.md`（Schema v3，写明 `Allowed Scope`、`Protected Contracts`、`Required-Modules` 及两级门禁命令）并提交固定 `K_SHA`。
2. **隔离克隆编队实现与单模块出票**：
   - `worktree.sh create <repo_dir> <run_id> <module_id> <K_SHA> --mode strict --tasks <tasks_rel>`
   - 由 `bbx-squad-lead` 闭环产出线性提交链并通过 `worktree.sh import-steps` 导入宿主仓得到 `MOD_SHA`。
   - 调用 `runtime/gate/verify-module.sh <repo_dir> <B0_SHA> <K_SHA> <module_id> <tasks_rel> <MOD_SHA> [astra_json carbon_json]` 实跑 Seatbelt 只读单测并签票。
3. **线性组装 `C_SHA`、全测与显式人工放行 CAS**：
   ```bash
   ~/.gemini/config/plugins/codex-blackbox/runtime/gate/assemble-candidate.sh <repo_dir> <bare_repo> <B0_SHA> <K_SHA> <mod:tasks:mod_sha> [...]
   ~/.gemini/config/plugins/codex-blackbox/runtime/gate/prepare-candidate.sh <repo_dir> <C_SHA>
   # 呈请用户确认冻结候选 C_SHA 后（用户在面板点击批准或明确同意后由主控执行 approve-candidate），调用：
   ~/.gemini/config/plugins/codex-blackbox/runtime/gate/promote-candidate.sh <repo_dir> <bare_repo> <C_SHA> <B0_SHA>
   ```
