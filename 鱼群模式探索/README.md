# 鱼群模式探索

鱼群把一件还说不清的事摆到眼前。每条鱼各自猜它是什么、怎样能让你感受到。你只管看、听、指出哪里像或不像，也可以什么都不选。

## 一份样品 · 一张桌子伸到街上

铺里有张长木桌，一头抵着后墙，一头穿过临街的窗洞，伸到梧桐树底下。

下午四点，楼上的阿婆下来剥毛豆，坐在树荫里。谁来坐，师傅就把零件盘往自己跟前收一收，拿块干净抹布擦出一人宽的地方。

天黑了，桌上已经摆开一盘棋。最里头，师傅还在给一只车轮校圆。有人隔着窗洞喊他，老陈，该你走了。

这份样品由宿主原生子智能体创作。它把修车铺与街坊客厅放进了同一幅画面。你可以只对其中一处改口，下一份仍然保留完整场景。

## 开始使用

在本目录的 Codex 或 Antigravity 对话中使用 [swarm-ideas](.agents/skills/swarm-ideas/SKILL.md)。主控只负责传递、陈列和介绍，用户询问时再解释。样品可以来自任何题材。形式可以是整体场景、关系图、概念插画、分镜、声音或一次编程体验。越是模糊的需求，越要保留完整语境。

首猜、跨媒介表达和后续改稿都由宿主实际派出原生子智能体。第一份回来就展示，不等齐。创作者可按需使用命令行 `show` 辅助生成。此命令用已登录的 Codex CLI 和 agy 按各自额度生成不同猜想。需 Node.js 22.13 以上。仅在用户明确要试软件交互时才走 `start`，该路径还需要本机 Chrome 与 `npm ci --ignore-scripts`。

- 想先感受改口的效果，试 [旅行明信片](docs/iterations/samples/travel-1.html) → [猜地点版](docs/iterations/samples/travel-2.html)。其他离线样稿有 [分岔排障](docs/iterations/samples/release.html)、[决策岔口](docs/iterations/samples/price.html) 或 [论文方向筛子](docs/iterations/samples/invite.html)。
- 想在会话里继续看样、恢复链接或查一次失败，见 [宿主调用手册](docs/cookbook/harness.md)。
- 想看实验如何演进，见 [迭代记录](docs/iterations/README.md) 和 [设计取舍](.agents/notes/README.md)。
- 想修改系统，先读 [工作区约定](AGENTS.md)、[研究基线](docs/2026-12-03-swarm-research.md)、[架构](docs/architecture.md)、[事件契约](docs/event-producer-consumer.md) 与 [验收方法](docs/testing.md)。

本工作区使用 S3 探索性打样。与 BBX 主干双向隔离，运行时不导入主干模块，不进入 BBX 发布包。实验作品是临时耗材，不合并到生产项目。
