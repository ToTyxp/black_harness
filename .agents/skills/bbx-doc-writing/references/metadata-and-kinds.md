# 元数据与分类

## 描述读者打开页面的时机

以[文档标准](../../../../docs/AGENTS.md)为准。除标准自身外，文档目录下的 Markdown 知识页均从首行 `---` 开始，每个键独占一行且只写一次，以 `---` 或 `...` 结束。使用单行标量，含特殊标点时用成对引号包住值。

`description` 用 15–220 个字符交代覆盖对象和具体使用场景。让读者只看描述就能判断该打开哪一页。

- 正例为“核对工兵租约的状态转换、停止证明与释放条件，排查中止后仍无法重派的问题。”
- 反例为“全面介绍最先进的架构最佳实践”。它没有指出对象、适用条件或可解决的问题。

## 由仓库相对路径确定 kind

| 目标路径或匹配规则 | `kind` 与模板 |
| --- | --- |
| [docs/architecture.md](../../../../docs/architecture.md) | [architecture-overview](../templates/architecture-overview.md) |
| [docs/architecture/](../../../../docs/architecture/) 下直属的 Markdown 域文档 | [architecture-domain](../templates/architecture-domain.md) |
| [docs/philosophy.md](../../../../docs/philosophy.md) | [philosophy](../templates/philosophy.md) |
| [docs/lifecycle.md](../../../../docs/lifecycle.md) 或 [docs/rollback.md](../../../../docs/rollback.md) | [governance-reference](../templates/governance-reference.md) |
| [docs/postmortem/README.md](../../../../docs/postmortem/README.md) | [postmortem-index](../templates/postmortem-index.md) |
| 复盘目录下按 `NNNN-*.md` 命名的四位编号事故页 | [postmortem](../templates/postmortem.md) |

只写 `description` 与 `kind`。设计哲学页另保留 `trigger: model_decision`，供规则软链使用。禁止增添 `tags`、`audience` 等字段。移动页面后重新推导类别，未匹配时先核实归属，禁止自造类别或复用近似模板。

Skill 入口单独使用 `name` 与非空 `description`。名称等于目录名，由小写字母和数字组成的词以单个连字符分隔。可选控制键仅有 `disable-model-invocation` 和 `user-invocable`。参考资料与模板不套用 Skill 入口元数据。

## 引用与豁免

从最终页面所在目录计算相对链接，打开目标核对文件、章节或套件标识。引用代码时指向文件并在正文写符号名，避免依赖行位置。模板中的示例链接复制后也要重新定位。

根 README、根 AGENTS 和文档目录下的现状页面禁止本地链接带 `#L42`、`#L10-L20` 等行号片段。正文和行内代码禁止游离的 7–40 位十六进制提交 SHA，至少含一个 A–F 或 a–f 字母才命中。纯数字和 URL 内的哈希不计。事故复盘目录不受此项限制。

确需固定发布基线时，在引用同行附 `<!-- volatile-ref: allow pinned STABLE_RELEASES M2 SHA -->`，把理由换成实际固定依据。豁免只作用于该行，禁止用整页豁免替代核查。
