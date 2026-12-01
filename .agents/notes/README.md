# Agent Notes（架构与演进决策账本）

本目录记录「为什么这么定、放弃了哪些备选方案」，采用目录路径双轴状态机，不设中心索引文件以避免并发合流冲突。

## 路径与生命周期状态机

笔记统一命名为 `.agents/notes/<state>/<category>/yyyy-mm-dd-<slug>.md`：

- **生命周期轴（`<state>`）**：`proposed`（提案态，允许将来时） -> `implemented`（已交付，必须改写为现在时 `## Decision` 并删去 `## Proposal`、`## Plan`、`## Acceptance criteria`） -> `archived`（不再指导日常开发的旧记录，相对于主干基线永久只读冻结）；另有 `rejected`（废案博物馆）。
- **类别闭集轴（`<category>`）**：仅限 `feature`、`bug-fix`、`simplification`、`architecture`、`process`、`testing` 六类。
- **必填备选方案**：每篇笔记头部必须包含与所在目录一致的 `Status: <state>`，正文必须包含 `## Alternatives considered` 交代否决项及原因。

## 废案博物馆（`rejected`）启用条件

仅为防止后续会话重踩高诱惑力大坑而保留：当某个看似顺理成章的简化或设计因隐蔽硬约束被否决、且极易被新窗口智能体反复重提时，写入 `rejected` 记录当时的约束、否决原因与重启前提；日常随手放弃的小念头直接丢弃。
