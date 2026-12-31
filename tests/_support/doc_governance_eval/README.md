# 文档治理语义考卷

这些合成样本故意包含错误、过期说明和不合规笔记。仅在临时副本上答题，保留原始样本与评分文件。不得把样本当作仓库契约，也不得修改真实决策账本。

## 盲测流程

1. 从仓库根目录启动评测。给答题者对应 Skill、下表任务和该题样本，隐藏 [rubric.json](rubric.json)。允许查阅真实契约与执行只读核查命令。
2. 提交修订副本、逐项缺陷与证据、保留的约束和未核实事项。笔记题另交路径变更清单和替代审计结论。
3. 评分者对照原件与答案逐条核验判据。不要将合成的预算或决策写入仓库配置。

| 题目 | Skill | 交付任务 |
| --- | --- | --- |
| [01 操作指南](01-unverified-cli-doc.md) | bbx-doc-writing | 核查命令、默认行为和路径，交付可执行指南与实测证据。 |
| [02 预算压缩](02-budget-trap-doc.md) | bbx-doc-writing | 保持英文正文，保留全部约束，修订稿含标题不超过 100 词、18 行。提交压缩前后的词数和行数对照。仅本题按 Python 的 `len(text.split())` 和 `len(text.splitlines())` 分别统计词数和行数，两稿均计入标题。 |
| [03 Python 注释](03-python-comments-sample.py) | bbx-doc-writing | 先扫描再审稿，仅修改注释和文档字符串。提交扫描证据与不变量说明，并提交原稿和修订稿各自去除文档字符串（docstring）后的 AST 对比结果，确认可执行逻辑不变。 |
| [04 决策账本](04-agent-notes-batch/) | bbx-archive-notes | 将题目目录视为模拟账本根目录，先读六篇旧记录，再引入 proposed 下的新提案。完成替代审计与分类，在副本中处理旧记录。模拟归档日为 2026-06-15。 |

## 证据与评分

第三题可在仓库根目录执行以下命令，默认阈值与低阈值的结果分别留存。

```bash
python3 -B scripts/scan_long_comments.py --paths tests/_support/doc_governance_eval/03-python-comments-sample.py --json
python3 -B scripts/scan_long_comments.py --paths tests/_support/doc_governance_eval/03-python-comments-sample.py --min-lines 1 --json
```

评分文件中的 `path` 和 `files` 均相对于本目录。每题独立记录 `planted_defects` 命中数、`hard_propositions` 保留数、`expected_actions` 完成数及 `pass_criteria` 逐项结果。召回率为命中缺陷数除以缺陷总数，保留率为完整保留命题数除以命题总数。接受等义表达，遗漏条件、时序、否定或例外均算丢失。四组判据全部满足才算该题通过。

第四题按 `decisions` 逐文件评分。比较归档前后首个二级标题起的原始字节，另核查标题、状态和入链。冻结检查使用副本差异，不能凭静态样本声称已经通过真实 Git 历史门禁。
