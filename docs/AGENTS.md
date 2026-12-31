# BBX 文档标准

## 一项事实只在一处维护

先按读者要解决的问题选归属。其他页面只留一句必要上下文和指向权威位置的相对链接。下表路径均从仓库根目录算起。

| 位置 | 维护内容 |
| --- | --- |
| [根 AGENTS.md](../AGENTS.md) | 全仓工程约束、必读入口与验收命令 |
| [README.md](../README.md) | 用户入门、运行前提与常用操作 |
| [docs/AGENTS.md](AGENTS.md) | 文档分层、元数据、行文与审稿标准 |
| [docs/philosophy.md](philosophy.md) | 立项、拆分与长期设计取舍的判断原则 |
| [docs/architecture.md](architecture.md) | 全局拓扑、跨域红线与按域阅读入口 |
| [架构域文档](architecture/) | 各域独占的模块职责、公开契约、交接顺序与失败边界 |
| [docs/lifecycle.md](lifecycle.md) | 有状态资源的所有者、创建、失效与清理条件 |
| [docs/rollback.md](rollback.md) | 稳定发布基线、回滚前提与核验步骤 |
| [docs/postmortem/](postmortem/README.md) | 逃逸事故的排查时间线、根因、漏检原因与防复发门禁 |
| [.agents/notes/](../.agents/notes/README.md) | 具体决策、备选方案与否决理由，按账本状态管理，已归档记录永久冻结 |
| .agents/skills/ | 仓内按需执行的工作流、审稿示例与模板 |
| 生成区 | README 子命令表与架构代码真源清单由 `make gen` 生成，改源后重生成，禁止手抄 |
| 本地 TODO.md、IDEAS.md、LEARNINGS.md | 暂存待办、构想与个人经验，现状文档不得依赖这些文件 |

## 教程与参考

- 教程按操作依赖递进。先交代前提，再写每一步的命令、可观察结果与失败时的停止条件。
- 参考按读者检索的对象平铺。每节独立说明适用范围、契约和例外。操作流程与参考条目大段混写时拆开，互留入口。

## 元数据与模板

除本文件外，`docs/` 下每篇 Markdown 知识文档都以 YAML frontmatter 开头。首行写 `---`，每个键独占一行且只出现一次，以 `---` 或 `...` 收尾。必填 `description` 和 `kind`，只允许表中列出的额外字段。

`description` 用 15–220 个字符说明覆盖什么、何时打开，避免“最先进”“最佳实践”“全面介绍”等空话。`kind` 由仓库相对路径唯一确定，禁止自造类别。模板目录为 .agents/skills/bbx-doc-writing/templates/，下表文件名相对于该目录，每种对应一份模板。

| 仓库路径 | `kind` | 模板文件名 | 额外字段 |
| --- | --- | --- | --- |
| `docs/architecture.md` | `architecture-overview` | architecture-overview.md | 无 |
| `docs/architecture/*.md` | `architecture-domain` | architecture-domain.md | 无 |
| `docs/philosophy.md` | `philosophy` | philosophy.md | 保留 `trigger: model_decision`，供规则软链使用 |
| `docs/lifecycle.md`、`docs/rollback.md` | `governance-reference` | governance-reference.md | 无 |
| `docs/postmortem/README.md` | `postmortem-index` | postmortem-index.md | 无 |
| `docs/postmortem/NNNN-*.md`（四位编号） | `postmortem` | postmortem.md | 无 |

## 写作与引用

- 现状文档与源码注释用现在时，读者只凭 HEAD 即可理解。受管 Markdown 正文一段一物理行，换话题另起一段，禁止按列宽硬折行。
- 对照公开契约和测试核查事实。实际运行文中的命令，核对选项、默认值、路径和输出。无法验证时明确指出缺少的证据。
- 写清谁在什么条件下按何顺序做什么，区分必须、可以与禁止。保留否定保证、例外、责任归属和失败后果。内部注释解释不变量与破坏它的后果。
- 根 README、根 AGENTS 与 `docs/` 下的现状文档使用相对链接指向文件或稳定章节，禁止本地链接携带源码行号片段（如 `#L42`、`#L10-L20`）。事故复盘目录不受 `volatile-ref` 限制。
- 正文和行内代码禁止游离提交 SHA（7–40 位十六进制，至少含一个 A–F 或 a–f 字母）。纯数字与 URL 内的哈希不计。确需固定发布基线时，在引用同行附 `<!-- volatile-ref: allow <reason> -->`，将占位符换成具体理由，豁免仅限该行。

## 预算处理顺序（Relocate → Condense → Raise）

按 [doc-budgets.json](../doc-budgets.json) 同时核对行数和词数。新增受管文档预算须向用户申请。

1. **Relocate**。把越层内容移到权威位置，原处留一行链接。
2. **Condense**。删除真实冗余，逐项对照原文核验契约完整性，禁止靠合并无关段落或省略条件凑预算。
3. **Raise**。仍需空间时，向用户列出当前用量、原上限、建议上限与无法再压缩的理由，获批后调整并保留至少 5% 余量。

## 审稿清单（Slop）

- 删除重复规则、越层历史、阶段代号、会话独白、推理过程与“已完成”“待实现”等状态贴纸。
- 清除手抄的生成区、代码清单和逐行复述。多个同级方法共用的理由只在共同约束处解释一次。
- 拆开长段落墙，删去无助于检索的加粗。检查 [implemented/](../.agents/notes/implemented/) 笔记是否仍有将来时、提案章节或规划清单。
- 先审事实、条件和例外，再审归属与简洁度。依次运行 `make gen`、`make check-fast`、`make check`，复读最终差异。
