---
name: diff-dedup-review
description: >-
  当 Codex 完成某个黑箱分支实现、用户要求审查 git diff、或进入阶段交付去冗余时激活此技能。执行契约越界校验、测试门禁、针对 GPT 编码特征的 6 项去冗余重构手术，以及跨模块公共抽象收敛。
---

# Git Diff 准入审查与两级去冗余（Two-Stage Review & De-Redundancy）

借鉴 `obra/superpowers` 双阶段审查法，专门针对 GPT/Codex 易产生的“防御性膨胀、套壳抽象、重复造轮子、只增不删”进行外科手术式清理。

## 第一级：单接口分支准入（Per-Branch Review & Prune）

### Stage 1：机械门禁与契约合规（不可妥协）
1. 运行机械预检脚本，确保 `Protected Files`（接口签名与契约测试）零篡改：
   ```bash
   ./.agents/skills/diff-dedup-review/scripts/audit-diff.sh main codex/<change-id> openspec/changes/<change-id>/tasks.md
   ```
   - 若发现契约或测试被擅自修改，直接回滚违规文件或打回重写。
2. 在 `.worktrees/<change-id>`（或检出分支后）执行 `tasks.md` 中的 `Verification Gate` 单测命令，确认测试全绿。

### Stage 2：GPT 6 项去冗余手术（主控直接重构）
阅读 `git diff main...codex/<change-id>`，逐项检查并**直接用 `edit_file` 动刀瘦身**：

1. **剥离重复边界校验**：接口契约/外层 Schema 已保证的类型、非空与范围约束，删掉内部函数多余的 `if (!x)` / `isinstance` / 兜底默认值。
2. **清理空洞异常处理**：删掉仅 `catch (e) { throw e }` 或打印无上下文日志又重抛的冗余 `try/catch`。
3. **拍平一次性套壳（Inline One-off Wrappers）**：内联只被调用 1 次且无独立领域语义的私有小函数、单实现 Factory/Adapter 类与多余的配置参数。
4. **替换为公共层实现**：对照 [shared-prelude.md](../../../openspec/shared-prelude.md)，把 Codex 私自手写的通用解析/格式化/重试代码替换为已有公共函数或标准库。
5. **根除“只增不删”残留**：删除死分支、未使用的导入/变量、兼容垫片以及复述代码字面意思的废话注释。
6. **回归验证并合入主干**：
   - 重跑契约测试确认瘦身后依然 100% 全绿。
   - 合入 `main`（`git merge --no-ff` 或 `--squash`），调用 `./.agents/skills/codex-dispatch/scripts/worktree.sh cleanup <change-id>` 清理临时 Worktree。

---

## 第二级：阶段交付跨模块收敛（Milestone Consolidation — 复用成熟静态工具）

当多个黑箱接口合入后，不要手写简陋脚本，直接调用对应语言生态**成熟的开源静态分析工具**配合架构重构：

1. **成熟工具扫描（按项目实际语言选用）**：
   - **跨语言重复代码块检测**：`npx jscpd <src_dir>`（基于 Token 的克隆代码检测器）
   - **TypeScript / JS 死代码与冗余导出**：`npx knip`
   - **Python 死代码与未使用导入**：`ruff check --select F401,F841,ERA` + `vulture <src_dir>`
   - **Go / Rust**：`golangci-lint run`（启用 `unused`, `dupl`, `gocritic`） / `cargo clippy -- -D warnings`
2. **公共逻辑上提（Hoisting）**：
   - 将 2 个及以上黑箱模块中出现的相似私有逻辑提炼至公共模块（如 `src/shared/`）。
   - 立即登记到 [shared-prelude.md](../../../openspec/shared-prelude.md)，供后续 Codex 任务直接复用。
   - 若使用 OpenSpec 管理生命周期，将已交付的变更归档至 `openspec/changes/archive/` 并更新 `openspec/specs/`。
