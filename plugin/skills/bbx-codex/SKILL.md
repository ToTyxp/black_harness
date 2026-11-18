---
name: bbx-codex
description: >-
  当用户输入 /bbx-codex 或契约分支起点 K 已提交后激活此技能。在 $HOME/.gemini-codex-runs/ 非 /tmp 隔离池创建受管工作树，通过本机双回环口新/澳（SG/AU）智能网关自动优选通道调用 codex 0.170.0 (sol ultrafast / astra max, 1M)，内置两阶段超时熔断与会话续跑，并在升档 Astra 时自动写入不可降级双审标记。
---

# 受限隔离工作树派发、新澳智能选路、超时续跑与双极重铸（`/bbx-codex`）

1. **在非 `/tmp` 隔离池创建唯一受管工作树并预置提示词**：
   ```bash
   WT_DIR=$(~/.gemini/config/plugins/codex-blackbox/skills/bbx-codex/scripts/worktree.sh create <repo_dir> <run_id> <module_id> <K_sha>)
   # 由主控将任务说明写入 <wt_realpath>/.task-tmp/prompt.md（受锁 Worker 禁止调写文件工具，且 prompt_file 必须位于绑定工作树内）
   ```
2. **启动受钩子锁定的外层 Worker Subagent（自动接入本机 SG/AU 智能网关 `bridge` 口）**：
   - 子代理 Prompt 首行必须携带锁定头：`[SUBAGENT_LOCK role=worker task=<module_id> wt=<wt_realpath>]`
   - 子代理内部仅允许调用固定插件桥接器（桥接器会在 5 秒预算内自动核验本机网关 `SG/AU` 合规通道，无扰隔离注入代理，不改动宿主 `~/.codex/.env`）：
     ```bash
     ~/.gemini/config/plugins/codex-blackbox/skills/bbx-codex/scripts/codex-bridge.sh run-worker <sol|astra> <wt_realpath> <wt_realpath>/.task-tmp/prompt.md
     ```
   - **两阶段网络超时熔断（退出码 `75`）与安全续跑契约**：
     - **`phase=preflight` 且 `session_id=none`**：尚未启动 `codex` 会话（如当前星云与 Clash 均无可用的 `SG/AU` 出口），工作树 100% 未改动；排障恢复新/澳代理通道后，重新调用 `run-worker`。
     - **`session_id=<合法 UUID>`**（含 `phase=preflight` 下续跑拦截或 `phase=started` 运行中熔断）：直接调用 `resume-worker <sol|astra> <session_id> <wt_realpath> <wt_realpath>/.task-tmp/prompt.md` 原地续跑。
     - **`phase=started` 且 `session_id=unknown`**：`codex` 进程已启动但尚未输出会话 UUID 即触发熔断，工作树可能已有半成品改动；**严禁盲目自动重跑 `run-worker`**，须先检查工作树 `git status` 与 `[DIAGNOSTIC_ROLLOUT=...]`，必要时调用 `worktree.sh recast` 重置后再跑。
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
