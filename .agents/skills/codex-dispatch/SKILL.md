---
name: codex-dispatch
description: >-
  当接口契约、桩代码与红灯契约测试已提交基线后激活此技能。支持双模派发：自动挡（通过隔离 Subagent + Git Worktree 调用 Codex MCP 或 codex exec）与手动挡（创建隔离分支并输出标准黑箱交接指令供用户在外部 Codex 执行）。
---

# 双模派发 Codex 黑箱任务（Dual-Mode Codex Dispatch）

前置条件：`openspec/changes/<change-id>/tasks.md` 已就绪，且主干契约基线已 `git commit`。

## 步骤 1：创建 Git Worktree 隔离环境

无论采用自动挡还是手动挡，先基于当前契约基线创建隔离分支 `codex/<change-id>` 与目录 `.worktrees/<change-id>`，避免并发修改冲突：

```bash
./.agents/skills/codex-dispatch/scripts/worktree.sh create <change-id>
```

## 步骤 2：按场景选择派发模式

### 模式 A：自动挡（想法 1 融合版 — Subagent 上下文隔离调用）

适用场景：接口契约清晰、验收单测明确，希望全自动跑通实现或并发推进多个独立黑箱。

1. **严禁在主会话直接刷屏**：通过 `define_subagent`（开启 `EnableMCPTools: true`, `EnableWriteTools: true`）或 `invoke_subagent`（多任务并行时用 `run_workflow` 的 `parallel`）启动名为 `codex-worker` 的子智能体。
2. **子智能体执行指令模板**：
   - **优先走原生 MCP**（若用户已按 `.agents/mcp_config.example.json` 配置 `codex` MCP Server）：调用 MCP 的 `codex` 工具，`cwd` 指向 `.worktrees/<change-id>`，Prompt 为：
     > `Read AGENTS.md, openspec/shared-prelude.md, and openspec/changes/<change-id>/tasks.md. Implement ONLY the Allowed Files to make the Verification Gate pass with minimal, zero-redundancy code. Do not touch Protected Files. Commit your changes on branch codex/<change-id> when tests pass.`
   - **备选走 CLI（`codex exec`）**：调用 [codex-bridge.sh](./scripts/codex-bridge.sh)（需项目开启终端网络与 `.nvm` 读权限，或使用 `BypassSandbox: true`）：
     ```bash
     ./.agents/skills/codex-dispatch/scripts/codex-bridge.sh exec -p headless_worker -C .worktrees/<change-id> \
       "Read AGENTS.md, openspec/shared-prelude.md, and openspec/changes/<change-id>/tasks.md. Implement ONLY Allowed Files until Verification Gate passes, then git commit."
     ```
3. **子智能体返回格式**：只向主控返回三项内容——① 契约测试输出摘要；② 修改文件列表；③ 分支名 `codex/<change-id>`。随后主控立即衔接 `diff-dedup-review` 技能审查。

---

### 模式 B：手动挡（想法 2 增强版 — 黑箱工单交接）

适用场景：复杂核心算法、需要你在独立终端或 Codex App 中交互式盯盘调优。

直接向用户输出以下即拷即用的启动指令，然后挂起等待用户通知“审 `<change-id>`”：

```bash
cd .worktrees/<change-id> && codex "请先阅读 AGENTS.md、openspec/shared-prelude.md 和 openspec/changes/<change-id>/tasks.md，仅修改 Allowed Files 实现黑箱契约并跑通验收测试，完成后 git commit。"
```
