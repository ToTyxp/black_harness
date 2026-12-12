# 鱼群模式探索

在当前 Codex 或 Antigravity 对话里说一个还没想清楚的软件想法。宿主一边追问，一边把原话发给几个独立创作者。拿到第一份能点的原型就能试。关掉页面，回到同一段对话继续说。

> 用鱼群帮我做个读论文的小工具，我还说不清具体要什么。

> 保留第二份的操作，把第一份高亮证据的方式放进来。我只关心两篇论文为什么会得出相反的结论。

打开的是具体作品。提问、选稿、指出局部、合并多个想法、改口或叫停都留在原会话里。样例数据仅用于试用，首个操作通过不代表整套产品逻辑正确。

## 开始使用

以本目录为项目根目录，加载 [swarm-ideas](.agents/skills/swarm-ideas/SKILL.md) 后直接在宿主提出需求。首次安装在本目录执行 `npm ci --ignore-scripts`，需要 Node.js 22.13 以上、本机 Chrome 以及已登录的 Codex CLI 和 agy。真实试做会使用相应账号的模型额度。宿主未发现技能时可让它读取上面的 SKILL.md。

- 想先感受改口的效果，试 [旅行明信片](docs/iterations/samples/travel-1.html) → [猜地点版](docs/iterations/samples/travel-2.html)。其他离线样稿有 [分岔排障](docs/iterations/samples/release.html)、[决策岔口](docs/iterations/samples/price.html) 或 [论文方向筛子](docs/iterations/samples/invite.html)。
- 想在会话里继续试做、恢复链接或查一次失败，见 [宿主调用手册](docs/cookbook/harness.md)。
- 想看实验如何演进，见 [迭代记录](docs/iterations/README.md) 和 [设计取舍](.agents/notes/README.md)。
- 想修改系统，先读 [工作区约定](AGENTS.md)、[研究基线](docs/2026-12-03-swarm-research.md)、[架构](docs/architecture.md)、[事件契约](docs/event-producer-consumer.md) 与 [验收方法](docs/testing.md)。

本工作区对应 S3 探索性原型打样。与 BBX 主干双向隔离，运行时不导入主干模块，不进入 BBX 发布包。实验作品是临时耗材，不合并到生产项目。
