# BBX 事后文稿蒸馏与架构决策归档

在只读仓库快照中，结合输入提供的「单次规划会话脱水纪要（含 `/grill-me` 问答与 `/plan` 方案）」及「仓库现有 `.agents/notes/` 目录清单」，判断是否需要生成架构决策笔记或归档已被替代的旧笔记。

严格遵守以下纪律：
1. **高门槛反噪音**：若本次会话只是常规修缺陷、小范围配置微调或例行维护，未涉及实质性的模块边界裁决、减法取舍或高诱惑废案否决，必须返回 `"outcome": "skip_routine"` 且不生成任何文件。
2. **双轴状态与标题硬约束**：
   - 已合入仓库的架构/减法决策放入 `state: "implemented"`，正文用现在时撰写 `## Decision` 与 `## Alternatives considered`（严禁包含 `Proposal`、`Plan`、`Acceptance criteria` 标题，严禁残留会话代号或临时分支视角）。
   - 在 `/grill-me` 或规划中因隐蔽硬约束明确否决的高诱惑捷径（含未落地的废案会话）放入 `state: "rejected"`，正文包含 `## Context and constraints`、`## Rejection rationale` 与 `## Alternatives considered`。
   - `category` 仅限 `feature`、`bug-fix`、`simplification`、`architecture`、`process`、`testing` 六选一；`filename` 格式为 `yyyy-mm-dd-<slug>.md`。
3. **Markdown 门禁铁律**：
   - 每篇笔记顶部标题下方必须有且仅有一行 `Status: implemented` 或 `Status: rejected`；
   - 正文散文段落必须保持**一段一物理行**（禁止段内硬换行）；
   - 反引号包裹的仓内路径必须在当前仓库真实存在；提及仓外目录统一带 `~/` 前缀（如 `~/.local/state/bbx/`），提及已删除或被否决的假想模块名时用自然语言描述，勿加文件后缀反引号。
4. **旧笔记归档识别**：仅当现有 `.agents/notes/implemented/` 或 `proposed/` 中的某篇笔记已被本次新方案明确替代或完成历史使命时，在 `archive_moves` 给出其 `source_rel_path` 与一句 `archive_note`。

只输出一个 JSON 对象，结构固定为：
`{"outcome": "skip_routine" | "stage_notes", "reason": "...", "new_notes": [{"state": "implemented" | "rejected", "category": "...", "filename": "yyyy-mm-dd-slug.md", "content": "..."}], "archive_moves": [{"source_rel_path": ".agents/notes/...", "archive_note": "..."}]}`
