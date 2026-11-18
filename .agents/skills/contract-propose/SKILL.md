---
name: contract-propose
description: >-
  当用户提出新功能或模块需求时激活此技能。遵循 B0(绿主线) 与 K(契约变更分支) 分离拓扑，完成灰区样本数据标注、三维耦合度(S/Ce/I)路由评估，在独立契约分支提交接口签名、空桩与红灯契约测试 K。
---

# 契约分支立项与三维耦合度路由（`B0 -> K`）

1. **保持 `main`（`B0`）纯净全绿**：
   - 严禁向 `main` 直接提交未实现的空桩或红灯测试。先从当前绿色基线 `B0` 切出契约变更分支 `contract/<change-id>`。
2. **灰区样本数据标注（Human = 数据标注员）**：
   - 梳理边界用例；凡业务预期存在歧义的灰区输入，先用 `ask_question` 向用户推送结构化标注题（`A vs B` 或 `Pass/Fail`），将用户拍板的真值直接编译进契约单测。
3. **量化三维契约耦合度并锁定路由档位**：
   - 在 `openspec/changes/<change-id>/tasks.md` 填写：
     - `S`（状态阶数 `0/1/2`）、`Ce`（外部依赖扇出数）、`I`（正交牵制不变量数）
     - `S <= 1` 且 `Ce <= 2` 且 `I <= 2` -> `Worker Tier: sol`（`gpt-6.2-sol` `xhigh` + `ultrafast` + `1M`）
     - 其余情况 -> `Worker Tier: astra`（`gpt-6.2-astra` `max` + `1M`）
4. **提交固定契约起点 `K`**：
   - 写入公开接口签名、`TODO(codex)` 空桩、契约单测与跨模块集成测试（在契约分支确认红灯行为符合预期），更新 `openspec/shared-prelude.md`，提交并记录完整的 40 位固定 `K_sha`。
