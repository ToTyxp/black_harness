---
name: contract-propose
description: >-
  当用户提出新功能需求、模块设计或需要拆分任务给 Codex 时激活此技能。负责遵循 OpenSpec 与 TDD（红灯先行）规范，锁定只读接口契约、生成带 TODO(codex) 的黑箱桩代码、编写红灯契约测试，并签发受限黑箱任务工单。
---

# 契约锁定与黑箱立项（Contract-First Proposal）

融合 `Fission-AI/OpenSpec` 规格结构与 `obra/superpowers` 的契约测试先行（Red-Green-Refactor）纪律，在让 Codex 写任何业务实现前锁定不可篡改的边界。

## 执行步骤

1. **需求澄清与反造轮子检索**：
   - 若需求存在关键歧义，优先向用户提问厘清（或提示用户使用 `/grill-me`）。
   - 检查 `openspec/shared-prelude.md` 与项目现有依赖：能用标准库、项目已有公共函数或业界成熟轻量开源库解决的部分，直接纳入设计，严禁让 Codex 从零手写通用轮子。
2. **创建 OpenSpec 变更包**：
   - 若环境中已安装 `@fission-ai/openspec` CLI，可调用 `openspec new change <change-id>`；否则直接复制 [TEMPLATE](../../../openspec/changes/TEMPLATE/) 到 `openspec/changes/<change-id>/`。
   - 填写 `proposal.md`（含 Non-Goals）与 `design.md`（明确前置条件 Preconditions，告诉 Codex 哪些边界已由外层保证、无需在内部重复防御）。
3. **落地代码级硬契约（TDD Red 阶段）**：
   - **只读接口定义**：创建/更新接口类型、函数签名或协议文件。
   - **黑箱空桩（Stub）**：创建黑箱实现文件骨架，函数体仅抛出未实现标记（如 `throw new Error("TODO(codex): <change-id>")` 或 `raise NotImplementedError("TODO(codex)")`），使其可通过编译/语法检查。
   - **契约测试（Red）**：根据 `design.md` 中的 Given/When/Then 场景编写契约测试，运行测试并**确认其因 `TODO(codex)` 而失败（红灯）**。
4. **签发任务卡并打 Git 基线**：
   - 在 `openspec/changes/<change-id>/tasks.md` 中精确填写：
     - `Allowed Files`（仅黑箱实现文件）
     - `Protected Files`（接口文件、契约测试文件、`openspec/**`）
     - `Shared Prelude`（必须复用的已有函数/库）
     - `Verification Gate`（单测与类型检查命令）
   - 若新增了公共基础类型或工具，同步登记至 [shared-prelude.md](../../../openspec/shared-prelude.md)。
   - 提交 Git 基线（例如 `git commit -m "spec(<change-id>): lock contract, stub, and red tests"`），然后衔接 `codex-dispatch` 技能派发实现。
