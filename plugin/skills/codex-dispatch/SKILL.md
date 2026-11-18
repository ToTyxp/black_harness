---
name: codex-dispatch
description: >-
  当契约分支起点 K 已提交后激活此技能。在 $HOME/.gemini-codex-runs/ 非 /tmp 隔离池创建独立工作树，按耦合度调用 codex 0.170.0 (sol ultrafast / astra max, 1M)，并在升档 Astra 时自动写入不可降级双审标记。
---

# 受限隔离工作树派发、升档留痕与双极重铸

1. **在非 `/tmp` 隔离池创建唯一工作树**：
   ```bash
   WT_DIR=$(~/.gemini/config/plugins/codex-blackbox/skills/codex-dispatch/scripts/worktree.sh create <repo_dir> <run_id> <module_id> <K_sha>)
   ```
2. **启动受钩子锁定的外层 Worker Subagent**：
   - 子代理 Prompt 首行必须携带锁定头：`[SUBAGENT_LOCK role=worker task=<module_id> wt=<wt_realpath>]`
   - 子代理内部仅允许调用固定插件桥接器：
     ```bash
     ~/.gemini/config/plugins/codex-blackbox/skills/codex-dispatch/scripts/codex-bridge.sh run-worker <sol|astra> <wt_realpath> <prompt_file>
     ```
   - `sol` 自动注入 `gpt-6.2-sol` + `xhigh` + `ultrafast` + `1M`；`astra` 自动注入 `gpt-6.2-astra` + `max` + `1M`，并在工作树所属仓库的 `.git/gate-receipts/escalations/` 下自动落盘不可降级的 `dual-judge` 升档记录。
3. **两轮停火与双极基因萃取重铸**：
   - 上游契约缺失按 `[BLOCKED_ON_DEPENDENCY]` 回报契约层，不计入失败轮次。
   - 连续 2 轮自检未过时，在模块内填写 `recast-notes.md`（以 `卧槽老子怎么这么傻逼，这里写成这个B样子：` 与 `卧槽这里写得太棒了，狗屎其他 slop 拖慢了这么绝妙的设计：` 开头），然后调用重铸重置命令将白名单文件还原回 `K` 空桩：
     ```bash
     ~/.gemini/config/plugins/codex-blackbox/skills/codex-dispatch/scripts/worktree.sh recast <repo_dir> <wt_realpath> <K_sha> <tasks_rel_path>
     ```
   - 若 `sol` 重铸 1 次仍未过，升档调用 `run-worker astra`。
4. **宿主侧单模块白名单提交**：
   ```bash
   MOD_SHA=$(~/.gemini/config/plugins/codex-blackbox/skills/codex-dispatch/scripts/worktree.sh commit-from-host <repo_dir> <wt_realpath> <K_sha> <tasks_rel_path> "feat(<module_id>): implement contract")
   ```
