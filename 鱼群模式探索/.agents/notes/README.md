# 鱼群决策记录

按 DeepSeek Harness 的 Agent Notes 思路组织中文记录。现状看工作区 README、架构和契约，单次实测看 [迭代记录](../../docs/iterations/README.md)，操作步骤进 cookbook，真实逃逸事故单独写 postmortem。每项非机械改动与所属决策同批交付，沿用已有主题时更新原文。

按 `状态/类别/首次提出日期-主题.md` 存放。类别只用 feature、bug-fix、architecture、simplification、process、testing。目录本身可检索，不另设决策总表。文件以标题、空行、Status 行开头，正文先交代 Problem，必写 Alternatives considered，使用相对链接关联证据。

- proposed 记录 Proposal、Acceptance criteria 和 Risks，实验尚未完整验收时保留这里。
- implemented 记录 Decision 和 Consequences，用现在时表述已交付选择，同步事实和公开入口。
- rejected 保留值得防止重试的废案，Status 行写明原因，保留原提案和重新考虑条件。
- archived 只接收不再指导工作的已实施记录，保留 implemented 状态，添加 Archived 日期，修复入链后冻结。归档不作为现行依据。

改变决策时新建记录并双向关联，不能把旧决策改成相反含义。每次回看可从迭代记录找到当时的固定输入、同条件比较、证据、局限和对应提交。
