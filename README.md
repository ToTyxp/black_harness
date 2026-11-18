# Gemini × Codex 契约灰盒双模协作底座

本工作区融合了业界成熟开源方案（拒绝重复造轮子），实现了 **Antigravity（Gemini 主控：规划 / 锁契约 / 审 Diff / 去冗余）** 与 **OpenAI Codex（GPT 搭档：受限黑箱实现）** 的标准化软件工程协作流。

## 1. 站在哪些成熟开源项目肩膀上？

| 层次 | 借鉴/兼容的成熟项目与标准 | 在本底座中的落地位置 |
| :--- | :--- | :--- |
| **规格与契约管理** | [**Fission-AI/OpenSpec**](https://github.com/Fission-AI/OpenSpec) | `openspec/` 目录与 `config.yaml` 完全兼容官方格式，既可直接维护 Markdown，也可随时运行 `npx @fission-ai/openspec` CLI |
| **TDD 与双阶段审查纪律** | [**obra/superpowers**](https://github.com/obra/superpowers) | 采纳 `Red-Green-Refactor` 契约测试先行 + `Stage 1 契约合规 / Stage 2 代码瘦身` 双阶段审查法 |
| **跨智能体规则协议** | [**AGENTS.md 开放标准**](https://agents.md) + Antigravity 分层规则 | `AGENTS.md`（双端共读：反 GPT 冗余铁律）+ `GEMINI.md`（仅主控读取：防止越界代写业务代码） |
| **隔离执行与多模型桥接** | **Git 原生 `worktree`** + **Codex 官方 `mcp-server` / `exec`** | `.codex/config.toml` + `.agents/mcp_config.example.json`（未来若需接入更多模型还可无缝换用开源 `pal-mcp-server`） |
| **交付期静态去重/死代码** | **`jscpd` / `knip` / `ruff` + `vulture` / `golangci-lint`** | 在 `diff-dedup-review` 技能中直接按语言调用成熟静态扫描器，不手写造轮子 |

---

## 2. 一次性打通 nvm 下的 Codex CLI（可选，用于开启“自动挡”）

你的 `codex` 安装在 `nvm` 等非默认系统路径下，仓库已内置自动寻址桥接脚本 `.agents/skills/codex-dispatch/scripts/codex-bridge.sh`（自动扫描 `nvm` / `Homebrew` / `fnm` / `Volta` 并补齐匹配的 `node` PATH）。

只需将 `.agents/mcp_config.example.json` 中的配置合并进全局 `~/.gemini/config/mcp_config.json`：

```json
{
  "mcpServers": {
    "codex": {
      "command": "/Users/yangxp/Gemini_codex/.agents/skills/codex-dispatch/scripts/codex-bridge.sh",
      "args": ["mcp-server"]
    }
  }
}
```

配置后可在 Antigravity 右上角 **`...` > `MCP Servers`** 看到 `codex` 已就绪。
*(注：如果你偏好纯手动在终端跑 Codex，不配 MCP 也完全不影响“手动挡”全流程使用！)*

---

## 3. 日常开发 4 步实操口令

1. **立项锁契约（对我说）**：
   > “我们要做一个 `<模块/功能>`，先按契约模式立项（或输入 `/grill-me` 先对齐细节）。”
   - **我的动作**：创建 `openspec/changes/<id>/` -> 写只读接口定义 + `TODO(codex)` 空桩 + 红灯契约测试 -> 更新 `openspec/shared-prelude.md` 公共索引 -> 提交 Git 基线。

2. **黑箱实现（自动挡 / 手动挡任选）**：
   - **自动挡（对我说）**：“派给 Codex 自动实现 `<id>`。” -> 我拉起隔离 Worktree 与子代理调 Codex 跑通测试，不污染主对话上下文。
   - **手动挡（你在终端跑）**：运行我给你的单行命令进入 `.worktrees/<id>` 用 Codex 实现，跑通后对我说：“审 `<id>` 分支。”

3. **单点 Diff 审查与去冗余（我的动作）**：
   - 自动跑 `audit-diff.sh` 校验契约与测试未被篡改 -> 逐行审 `git diff` -> 直接动刀砍掉 GPT 多余的防御判空、套壳 Wrapper 与重复工具函数 -> 回归测试全绿后合入 `main` 并清理 Worktree。

4. **里程碑全局收敛（对我说）**：
   > “做一次阶段交付去冗余收敛。”
   - **我的动作**：调用 `jscpd` / 死代码扫描工具排查跨黑箱相似逻辑，上提至公共层并登记回 `openspec/shared-prelude.md`。
