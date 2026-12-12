# 验收方法

## 固定算法

在本目录运行 `npm test`。覆盖事件顺序、重放、过期反馈、独立启动、连接取消、完全重复归组、回执读取和统计口径。CLI 协议由本地替身验证，不发真实模型请求。

`npm run test:browser` 使用本机 Chrome 和独立临时配置，验证首次操作、直链、命令等待、改口、引用、恢复及离线样稿。测试作品和回答均为固定输入，不等于真实模型可用性。受限平台可能要求批准启动浏览器与本机回环服务。

`make -C .. check-fast` 验证主仓布局、文档和边界。鱼群试验不更改主干配置。静态检查和真实浏览器结果分开记录。

## 模型与体验

下表中，只有读取历史或重算冻结对照不使用模型额度。运行真实生成前确认当前题目和要发送的材料。

| 命令 | 观测内容 |
| --- | --- |
| `npm run models` | 同题筛选最低推理档候选，按已验证的交付中位数排序 |
| `npm run study -- swarm reading` | 在热池运行固定题和模拟改口 |
| `node benchmarks/width.mjs 1 2 4 8` | 每次改变创作者数量，比较首轮速度、交付数和归组 |
| `node benchmarks/acceptance.mjs swarm travel project memory music` | 从发题计到另一浏览器的可见变化，带 --warm 单测预热首轮 |
| `node benchmarks/first.mjs` | 同题交替测试两种首稿长度建议 |
| `node benchmarks/curation.mjs` | 冻结输入，重新向模型请求语义归组 |
| `node benchmarks/pairs.mjs` | 无模型，按独立模型参照重算误合和漏合 |
| `npm run report -- tmp/sessions/SESSION` | 无模型，只读本机账本重算各阶段结果 |

时长单位为毫秒。先看 mode 列。在 sample 模式，ready 表示可在对话里陈列的样品，first 计到第一份通过格式和必要媒体检查；在 prototype 模式，ready 表示通过浏览器首个操作检查的原型，first 计到该检查成功。third 依最终分组回算，complete 包括收尾归组。缺少第三个方向或主动打断的整轮时长留空。ready 为通过操作检查的数量，builds 是制作请求，stoppedBuilds 是停止时尚未交付也未失败的制作数。完成轮次用 ready 除以 assessedBuilds，提案失败单列。cancelledRequests 仅统计实际中止的模型请求。用量按 CLI 单列，不能从订阅 Token 数直接推出美元费用。主控的提问用时不再从后台推断。

验收时还要亲自检查是否表达原话、能否上手、模拟反馈是否生效、有没有把不同操作错误归组，以及原型中显示的数字是否仅为示意。模型评审与用户偏好分开标记。
