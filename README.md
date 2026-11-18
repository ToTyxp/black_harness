# Gemini × Codex 契约黑盒协作底座（V4 定型版）

本仓库实现了 **三段式隔离契约拓扑（`B0 绿色主线 -> K 契约变更分支 -> C 只读合并候选`）**，由 **Gemini 4 Carbon (High)** 担任架构与门禁验收官，按契约三维耦合度调度 **GPT-6.2 Sol / Astra（全员 1M 上下文）** 完成受限黑盒实现。

## 1. 四大战位与耦合度路由矩阵（全员 `1M` 上下文）

| 角色 | 模型与档位 | 触发规则 |
| :--- | :--- | :--- |
| **日常编码主力** | `gpt-6.2-sol` (`xhigh` + `ultrafast` + `1M`) | 契约耦合度 `S <= 1` 且 `Ce <= 2` 且 `I <= 2` |
| **攻坚编码主力** | `gpt-6.2-astra` (`max` + `1M`) | `S == 2` 或 `Ce >= 3` 或 `I >= 3`，或 `Sol` 经 1 次双极重铸仍未过 |
| **只读双盲评委** | `gpt-6.2-astra (xhigh, 1M)` × `Gemini 4 Carbon (High, 1M)` | 针对固定模块提交 SHA 审查硬编码、冗余与契约合规并签票 |
| **显式 `/plan` 终审** | `gpt-6.2-astra` (`max` + `read-only` + `1M`) | **仅限显式 `/plan` 模式且经人工拍板同意后调用**（最多 2 轮清零 P0/P1） |

## 2. 核心安全红线与脚本入口

- **非 `/tmp` 独立工作树池**：[worktree.sh](.agents/skills/codex-dispatch/scripts/worktree.sh) 统一在 `$HOME/.gemini-codex-runs/` 下创建工作树（避开 Codex 默认可写的 `/tmp`），不软链宿主 `.env` 或可写数据。
- **双层写拦截**：外层子代理由 [.agents/hooks.json](.agents/hooks.json) + [subagent-guard.py](.agents/scripts/subagent-guard.py) 禁用直接写工具；内层由 [codex-bridge.sh](.agents/skills/codex-dispatch/scripts/codex-bridge.sh) 强制 `codex -a never exec --cd <wt> --sandbox workspace-write`。
- **只读候选验证与三票原子 CAS 发布**：[prepare-candidate.sh](.agents/skills/diff-dedup-review/scripts/prepare-candidate.sh) 仅组装已签票的固定模块 SHA 并在只读源码树（[run-readonly-check.sh](.agents/skills/diff-dedup-review/scripts/run-readonly-check.sh)）上运行全量测试；集齐「评审票 + 只读测试票 + 推进前同一 `C` 的人工确认票」后，由 [promote-candidate.sh](.agents/skills/diff-dedup-review/scripts/promote-candidate.sh) 对专用裸发布库执行纯引用 `git update-ref` CAS 更新（绝不执行 `git checkout -f`）。
- **模块内双极重铸复盘**：连续 2 轮不过或 Slop 淹没时，按 [recast-notes.md](openspec/changes/TEMPLATE/recast-notes.md) 两句原话提纯内核并重置回 `K` 空桩重铸。
