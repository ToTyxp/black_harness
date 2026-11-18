---
name: diff-dedup-review
description: >-
  当模块提交固定 SHA 就绪或进入候选组装发布时激活此技能。执行双盲只读评委 (Astra xhigh × Carbon High) 硬编码与冗余签票、只读候选树 C 全量验证、推进前同一 C 人工确认、以及专用裸发布库纯引用原子 CAS 发布。
---

# 固定 SHA 双盲评审、只读候选验收与三票 CAS 发布

## 阶段 1：针对固定模块提交 SHA 的双盲只读评审
1. 对每个待合入的固定 `MOD_SHA`（绝不按分支名），并行唤醒两位只读评委（`1M` 上下文）：
   - **评委 A（`gpt-6.2-astra xhigh`）**：`./.agents/skills/codex-dispatch/scripts/codex-bridge.sh run-reviewer <ro_dir> <prompt_file>`
   - **评委 B（`Gemini 4 Carbon High`）**：只读 `research` 子代理
2. 重点核查：**面向测试特判硬编码、写死路径/端口、无语义魔法值、私造公共层已有的轮子、多余防御套壳**。
3. 双方通过后，调用 `record-receipt.py review` 签发绑定 `(K_sha, MOD_SHA)` 的通过票据（一旦模块产生新提交，旧票自动作废）。

## 阶段 2：组装只读候选 `C` 并执行全量门禁
```bash
./.agents/skills/diff-dedup-review/scripts/prepare-candidate.sh \
  <work_repo> <release_bare_repo> <B0_sha> <K_sha> <tasks_csv> "<full_test_cmd>" <MOD_SHA_1> [<MOD_SHA_2> ...]
```
- 集成测试若失败，按公开入口反例精准定责：单模块违规退对应模块负责人；胶水或契约漏项退回修正 `K'`。

## 阶段 3：推进前对同一 `C` 人工确认 + 纯引用原子 CAS 发布
1. 导出同一固定 `C` 到只读目录，通过 `run-readonly-check.sh` 运行外层演示脚本向用户展示样例输出。
2. 用户确认后调用 `record-receipt.py human --approved true` 签发人工放行票据。
3. 执行专用裸发布库纯引用 CAS 推进（无 `git checkout -f`）：
   ```bash
   ./.agents/skills/diff-dedup-review/scripts/promote-candidate.sh <work_repo> <release_bare_repo> <C_sha> <B0_sha>
   ```
