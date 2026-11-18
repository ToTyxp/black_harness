---
name: codex-dispatch
description: >-
  当契约分支起点 K 已提交后激活此技能。在 $HOME/.gemini-codex-runs/ 非 /tmp 隔离池创建独立工作树，通过带 [SUBAGENT_LOCK] 锁的外层子代理调用 codex -a never exec 实现黑盒，并在宿主侧校验白名单后生成固定模块提交 SHA。
---

# 受限隔离工作树派发与模块内双极重铸

1. **在非 `/tmp` 隔离池创建唯一工作树**：
   ```bash
   WT_DIR=$(./.agents/skills/codex-dispatch/scripts/worktree.sh create <repo_dir> <run_id> <module_id> <K_sha>)
   ```
   - 严禁置于 `/tmp`，严禁软链宿主 `.env`、`data` 或共享可写目录。
2. **启动受钩子锁定的外层 Worker Subagent**：
   - 使用 `define_subagent` / `invoke_subagent`（`Workspace: "inherit"`，由 `.agents/hooks.json` 拦截一切直接写文件工具，仅放行绑定的 `codex-bridge.sh`）。
   - 子代理 Prompt 首行必须携带锁定头：
     `[SUBAGENT_LOCK role=worker task=<module_id> wt=<wt_realpath>]`
   - 子代理内部调用：
     ```bash
     ./.agents/skills/codex-dispatch/scripts/codex-bridge.sh run-worker <sol|astra> <wt_realpath> <prompt_file>
     ```
3. **两轮停火与双极基因萃取重铸**：
   - 若遇到上游公共模块契约未定义行为，立即按 `[BLOCKED_ON_DEPENDENCY]` 回报契约层，不计入失败轮次。
   - 若连续 2 轮模块自检未过或被模块评审退回判定为 Slop 淹没，Worker 在模块内填写 `recast-notes.md`（以 `卧槽老子怎么这么傻逼，这里写成这个B样子：` 与 `卧槽这里写得太棒了，狗屎其他 slop 拖慢了这么绝妙的设计：` 开头），重置为 `K` 空桩重铸；若 `sol` 重铸 1 次仍不过，升级为 `astra`（`max, 1M`）。
4. **宿主侧白名单校验提交**：
   ```bash
   MOD_SHA=$(./.agents/skills/codex-dispatch/scripts/worktree.sh commit-from-host <repo_dir> <wt_realpath> <K_sha> <tasks_rel_path> "feat(<module_id>): implement contract")
   ```
   产出不可变的 40 位固定 `MOD_SHA`，移交只读双盲评委审查。
