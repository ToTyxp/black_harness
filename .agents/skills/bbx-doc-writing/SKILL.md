---
name: bbx-doc-writing
description: 编写、重构或审查 BBX 文档、Python 与 JavaScript 注释及诊断信息时使用，核验实际行为、契约完整性、文档归属与预算。
---

# BBX 文档编写与审稿

## 七步工作流

1. 读[根工程规则](../../../AGENTS.md)和[文档标准](../../../docs/AGENTS.md)。从目标页面追到公开契约、实现、策略和测试，列出改动涉及的事实及其权威来源。改模块边界或公开契约前读[架构总览](../../../docs/architecture.md)。
2. 按读者的问题确定唯一归属。教程按前提、操作、结果和停止条件递进，参考按对象独立成节。大段混写时拆开并互链。具体决策归[决策账本](../../../.agents/notes/README.md)，逃逸事故归[复盘目录](../../../docs/postmortem/README.md)。
3. 查[元数据与分类](references/metadata-and-kinds.md)，按目标路径选下方模板。更新既有页面时保留受检章节、契约词条和生成区边界。新页面替换模板提示语，并从目标文件所在目录重新计算相对链接。
4. **Test, do not assume**。按[实操证据清单](references/review-and-budgets.md)实际运行文中命令，比较显式选项与省略选项的行为，核实路径、输出、退出状态和失败边界。不能执行时注明缺少的证据，禁止把推断写成实测结论。
5. 按[行文与注释标准](references/prose-standard.md)逐条保全契约，再清理冗余。现状文档与注释只描述 HEAD 的行为。Markdown 正文一段一物理行。超预算按 Relocate → Condense → Raise 处理。
6. 在有执行权限的仓库根目录依次运行 `make gen`、`make check-fast`、`make check`。核对生成差异，修正源头后重验。只读工兵返回编辑与未验事项，由宿主执行验测。
7. 二次通读最终 diff。第一遍逐项核对原命题、证据、例外与失败后果，第二遍检查归属、链接、简洁度与预算。按[新人测试](references/review-and-budgets.md)检查阅读路径，交付时列出实际验测结果与尚未证实的事实。

## 按目标选模板

| 读者要查什么 | 模板 |
| --- | --- |
| 全局拓扑、域入口与红线 | [架构总览](templates/architecture-overview.md) |
| 单域职责、交接顺序与失败边界 | [架构域](templates/architecture-domain.md) |
| 立项、拆分与长期取舍 | [设计哲学](templates/philosophy.md) |
| 资源生命周期或稳定版回滚 | [治理参考](templates/governance-reference.md) |
| 事故收录范围与复盘要求 | [复盘索引](templates/postmortem-index.md) |
| 单次逃逸事故与防复发证据 | [事故复盘](templates/postmortem.md) |

源码审稿直接使用[注释审计方法](references/prose-standard.md)。审稿任务仅报告有证据的问题、影响与建议，未获改写授权时保留原稿。
