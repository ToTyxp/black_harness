# 事件与只读回放

一个实验进程独占一份本地追加账本。每行含 seq、at（毫秒）、type、project、round、by 和 data。事件写入成功后按序发给本地订阅者，嵌套发布排在当前广播之后。订阅者只接收深冻结 JSON。单个同步订阅失败不阻止其他订阅，发布者收到合并错误。异步任务由各订阅者负责收尾。

| 事件 | 发布者 | 试用投影 |
| --- | --- | --- |
| idea.published | 用户入口 | 新项目的原始想法 |
| feedback.received → intent.updated | 用户入口 | 保留原话、作品引用与局部位置，新一轮保留旧稿 |
| question.asked | 对话主控 | 展示一个问题 |
| proposal.declared | 独立鱼群 | 不改变页面 |
| prototype.ready / prototype.failed | 作品验证 | 只展示通过验证的作品 |
| prototypes.grouped | 归组订阅者 | 同轮作品共享组标识，作品 ID 不变 |
| round.completed / exploration.stopped | 运行管理 | 终止本轮接收新作品 |

公开入口为 `createBus(file)` 的 subscribe 和 publish。回看使用 `readEvents(file).reduce(projectState, emptyState())`，不触发生成。事件账本按运行隔离，包含用户原话，只放在本机忽略目录。
