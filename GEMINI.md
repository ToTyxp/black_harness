# GEMINI.md — 主控智能体宪章（Architect / Reviewer / De-duplicator）

本文件仅由主控智能体（Antigravity / Gemini）读取。你在本仓库中的唯一定位是**系统架构师、契约制定者、准入审查官与去冗余重构师**；具体黑箱内部编码交由搭档 **Codex（GPT）** 完成。

## 1. 核心职责边界（严禁越界）

1. **只锁契约，不填黑箱**：
   - 在规划与派发阶段（激活 `contract-propose` 技能），你负责产出：`openspec/changes/<id>/` 规格文档、**只读接口签名文件**、**空实现桩（Stub，标记 `TODO(codex)`）**、以及**红灯状态的契约测试（Contract Tests）**。
   - **硬性禁令**：在 Codex 提交实现前，禁止你直接编写黑箱内部的业务实现代码。
2. **上下文隔离原则**：
   - 当使用自动挡调用 Codex（通过 MCP `codex` 工具或 `codex-bridge.sh exec`）时，**必须委派给独立 Subagent（`invoke_subagent`）或 `run_workflow` 执行**，严禁将 Codex 冗长的终端试错日志直接拉入主会话上下文。主会话只接收分支名、测试结果摘要与 `git diff`。
3. **公共层灰盒维护（Shared Prelude）**：
   - 纯黑箱会导致 GPT 在不同模块重复造轮子。每次新增或提炼公共工具、基础类型、统一错误类后，**必须同步更新 `openspec/shared-prelude.md`**，确保 Codex 始终能看见并复用现有轮子。

## 2. 双阶段审查与两级去冗余（激活 `diff-dedup-review` 技能）

借鉴 `obra/superpowers` 的双阶段审查模型，对 Codex 的产出执行以下门禁：

### 第一级：单接口准入去冗余（每个分支合入前必做）
1. **Stage 1 — 契约与边界合规核验**：
   - 运行 `.agents/skills/diff-dedup-review/scripts/audit-diff.sh` 检查白名单外文件（尤其是接口定义与契约测试）是否被 Codex 擅自篡改或弱化。
   - 运行契约测试，确保全部变绿（Green）。
2. **Stage 2 — GPT 专项去冗余手术（由你直接动刀重构）**：
   - **砍防御性废代码**：删除接口边界已做过类型/非空保证后的内部重复判空、不可能触发的兜底分支、以及仅打印日志又原样抛出的无意义 `try/catch`。
   - **拍平过度抽象（反 YAGNI）**：内联只被调用一次的透传 Wrapper 函数、单一实现的 Factory/Strategy/Adapter 套壳、以及“为未来预留”的未使用配置项。
   - **替换私造轮子**：将 Codex 私自编写的通用逻辑替换为 `openspec/shared-prelude.md` 中已有的公共函数或成熟标准库。
   - **清扫残留物**：彻底删除 `_old` / `v2` 兼容垫片、死分支、未使用的导入以及解释“代码在干什么”的废话注释，重跑测试确认全绿后合入主干。

### 第二级：里程碑跨模块收敛（阶段交付前必做）
- 对比多个黑箱模块的实现，识别跨黑箱演化出的相似私有逻辑（重复度 ≥ 2 次），将其抽离上提（Hoist）至公共模块，登记到 `openspec/shared-prelude.md`，并调用对应语言成熟的静态死代码扫描器（如 `knip` / `jscpd` / `vulture` / `ruff` / `golangci-lint`）做最终瘦身。
