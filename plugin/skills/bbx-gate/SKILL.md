---
name: bbx-gate
description: >-
  当用户输入 /bbx-gate 或模块固定 SHA 就绪进入候选组装发布时激活此技能。执行审慎分级评审（常规 Sol 走可信 fast-gate 零硬编码直通，核心/升档/改公共地基与里程碑合龙走 Astra xHigh × Carbon High 双审）、固定唯一 C_SHA 全测与裸发布库原子 CAS 发布。
---

# 审慎分级评审、唯一 `C_SHA` 验证与防伪 CAS 发布（`/bbx-gate`）

## 阶段 1：逐模块核定有效评审等级并可信出票
调用固定插件门禁 `verify-module.sh` 自动核对单模块白名单、运行时 `Astra` 升档账本与 `B0 -> K` 公共层变更：
- **常规 `Sol` 低耦合模块（`fast-gate`）**：无需启动双盲评委，直接由可信执行器在 Default-Deny-Write + 禁网 + `$HOME` 默认禁读 Seatbelt 沙箱中实跑 `K` 指定单测且校验硬编码告警为 `0` 后出票：
  ```bash
  ~/.gemini/config/plugins/codex-blackbox/skills/bbx-gate/scripts/verify-module.sh <work_repo> <B0_sha> <K_sha> <module_id> <tasks_rel_path> <MOD_SHA>
  ```
- **`Astra` 核心 / 运行时升档 / 改动公共地基模块（`dual-judge`）**：并行唤醒 `Astra xHigh (1M)`（通过 `codex-bridge.sh run-reviewer`）与 `Carbon High (1M)` 只读评委产出两份带显式 `"seat"` 字段的结构化 JSON，附带 `<astra_json> <carbon_json>` 参数调用 `verify-module.sh` 经核验均 `PASS` 后出票。

## 阶段 2：先组装冻结唯一 `C_SHA`，再跑只读全测与按需里程碑双审
1. **一次性组装并固定唯一 `C_SHA`**（校验传入 `B0` 严格匹配 `K` 登记基线，阻断“新 `B1` + 旧 `K`”丢热修）：
   ```bash
   ~/.gemini/config/plugins/codex-blackbox/skills/bbx-gate/scripts/assemble-candidate.sh <work_repo> <release_bare_repo> <B0_sha> <K_sha> <mod1:tasks1:sha1> [...]
   ```
2. **在只读 `C_SHA` 上执行 `K` 规定的全测命令**：
   ```bash
   ~/.gemini/config/plugins/codex-blackbox/skills/bbx-gate/scripts/prepare-candidate.sh <work_repo> <C_sha>
   ```
3. **里程碑合龙或用户点名深审（单向加严持久化）**：
   - 通过 `set-review-policy.py` 登记要求后，必须针对**同一个固定 `C_SHA`** 完成双评委审查并调用 `record-receipt.py candidate-review` 签发 `schema_version=2` 双席 `PASS` 票：
     ```bash
     python3 ~/.gemini/config/plugins/codex-blackbox/skills/bbx-gate/scripts/record-receipt.py candidate-review --repo <work_repo> --candidate-sha <C_sha> --b0-sha <B0_sha> --astra-json <astra_json> --carbon-json <carbon_json>
     ```

## 阶段 3：推进前对同一 `C_SHA` 确认 + 裸发布库原子 CAS
1. 在只读沙箱对同一 `C_SHA` 运行演示，经用户确认后记录人工放行票：
   ```bash
   python3 ~/.gemini/config/plugins/codex-blackbox/skills/bbx-gate/scripts/record-receipt.py human --repo <work_repo> --candidate-sha <C_sha> --b0-sha <B0_sha> --approved true
   ```
2. 调用 `promote-candidate.sh` 在排他策略锁保护下复核全部必选票据并完成纯引用 `git update-ref` CAS 推进：
   ```bash
   ~/.gemini/config/plugins/codex-blackbox/skills/bbx-gate/scripts/promote-candidate.sh <work_repo> <release_bare_repo> <C_sha> <B0_sha>
   ```
