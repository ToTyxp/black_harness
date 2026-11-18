---
name: bbx-codex
description: >-
  当用户输入 /bbx-codex 或契约分支起点 K 已提交后激活此技能。在 $HOME/.gemini-codex-runs/ 非 /tmp 隔离池创建独立工作树，按耦合度调用 codex 0.170.0 (sol ultrafast / astra max, 1M)，内置上游网络超时熔断与会话续跑，并在升档 Astra 时自动写入不可降级双审标记。
---

# 受限隔离工作树派发、超时续跑、升档留痕与双极重铸（`/bbx-codex`）

1. **在非 `/tmp` 隔离池创建唯一工作树并预置提示词**：
   ```bash
   WT_DIR=$(~/.gemini/config/plugins/codex-blackbox/skills/bbx-codex/scripts/worktree.sh create <repo_dir> <run_id> <module_id> <K_sha>)
   # 由主控将任务说明写入 <wt_realpath>/.task-tmp/prompt.md（受锁 Worker 禁止调写文件工具，且 prompt_file 必须位于绑定工作树内）
   ```
2. **启动受钩子锁定的外层 Worker Subagent**：
   - 子代理 Prompt 首行必须携带锁定头：`[SUBAGENT_LOCK role=worker task=<module_id> wt=<wt_realpath>]`
   - 子代理内部仅允许调用固定插件桥接器（完成后通过 `send_message` 回传主控）：
     ```bash
     ~/.gemini/config/plugins/codex-blackbox/skills/bbx-codex/scripts/codex-bridge.sh run-worker <sol|astra> <wt_realpath> <wt_realpath>/.task-tmp/prompt.md
     ```
   - **上游网络超时熔断与续跑**：若遇远端网络拥塞触发退出码 `75`（`[CODEX_UPSTREAM_TIMEOUT] ... session_id=<uuid>`），可直接调用 `resume-worker <sol|astra> <session_id> <wt_realpath> <wt_realpath>/.task-tmp/prompt.md` 原地续跑。
3. **两轮停火与双极基因萃取重铸**：
   - 上游契约缺失按 `[BLOCKED_ON_DEPENDENCY]` 回报契约层，不计入失败轮次。
   - 连续 2 轮自检未过时，在模块内填写 `recast-notes.md`（以 `卧槽老子怎么这么傻逼，这里写成这个B样子：` 与 `卧槽这里写得太棒了，狗屎其他 slop 拖慢了这么绝妙的设计：` 开头），然后调用重铸重置命令将工作树 `HEAD` 与白名单文件还原回 `K` 空桩：
     ```bash
     ~/.gemini/config/plugins/codex-blackbox/skills/bbx-codex/scripts/worktree.sh recast <repo_dir> <wt_realpath> <K_sha> <tasks_rel_path>
     ```
   - 若 `sol` 重铸 1 次仍未过，升档调用 `run-worker astra`（自动按宿主登记的固定 `K_sha` 写入不可降级双审账本）。
4. **宿主侧单模块白名单提交**：
   ```bash
   MOD_SHA=$(~/.gemini/config/plugins/codex-blackbox/skills/bbx-codex/scripts/worktree.sh commit-from-host <repo_dir> <wt_realpath> <K_sha> <tasks_rel_path> "feat(<module_id>): implement contract")
   ```
