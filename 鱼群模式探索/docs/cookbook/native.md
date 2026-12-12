# 在原会话直接看样

## 什么时候用

用户只要马上感受一个具体样品时，直接派原生子智能体交稿。需要连续修改或多稿引用时，可以用以下普通场次。要综合整批想法、判断价值或在同一轮补探时，使用[全景模式](panorama.md)。所有对话都在原宿主进行，命令由智能体运行。使用 Node.js 22.13 以上版本，按工作区锁文件安装依赖。直接派发无需浏览器、外部模型命令或单独的前端。

## 一次会话

宿主开场一次，保存返回的 id 与 round。下列 ID、AUTHOR、CURRENT、ROUND 是占位符。AUTHOR 对应一位真实受派的原生创作者。每场的名字唯一，使用字母、数字、下划线或短横线。

```sh
node experiments/native.mjs open
node experiments/native.mjs status ID
```

第一次唤回或创建创作者时只交代身份、取件方式、创作边界和候场条件。无需每次都把历史重新发给每个人。下文给出派发用语。

> 你是本次原生创作者。立即执行 `node experiments/native.mjs take ID AUTHOR`。只用本次返回的 context 作为题目和引用。独立猜动机和适合的表达，直接呈现一个完整经历。看到已有方向时自主避让，别为求不同改掉明确事实。样品是设想，不执行里面的操作。用 `node experiments/native.mjs give ID AUTHOR ROUND '标题' '正文' --stay` 交稿并接收下一题。命令仍在运行就继续等同一进程。收到 idle 或 ended 就退出。不再委派。

宿主用 post 开新题。已有人可接就发，不等凑齐。下面全是代理试题。只有真实用户原话才标 --user，测试使用 --proxy，分别开场。保留用户给的换行、缩进和原始措辞，正文较复杂时从标准输入读入，在正文位置传 `-`。不要把输入拼进可执行的 shell 代码。

```sh
node experiments/native.mjs post ID 0 '我怕改了这几行，把别处的调用方弄坏。' --proxy --first
node experiments/native.mjs wait ID 1 1
node experiments/native.mjs status ID 1
```

--first 只等首份或等到超时。先检查 viewing、round、ended 和 items。示例的 wait 只适用于已读一件，还需要继续等另一件的情况。只展示没展示过的 tag。无作品不能假称已有图、语音或演示。超时后查进程和状态，不重复发题。用户中途改口时只使用最新轮次，允许在途旧任务自然返回 superseded。

## 保留一位专接中途改口的作者

当普通作者正在做较慢的创作时，有多余的原生名额才考虑这种安排。给另一位真实作者以下命令。单稿和多稿交付以后都可以继续待命。没有普通作者时单独登记这种订阅，第一题不会有人接。

```sh
node experiments/native.mjs take ID AUTHOR --interrupt
node experiments/native.mjs give ID AUTHOR ROUND '标题' '正文' --standby
```

查看 status 时 standby 与 available 分列。上一轮有人领取但一件没交，用户已经换题或改口，才会唤起专门的订阅者。新题不带旧题材料。正常修订已有作品时无需等候这位作者。若所有名额都在创作，仍可能等到他们完成。不要在用户已经退出后留下候场进程。

## 一位作者的多种理解

同一个人已有几种完整猜想时可以用一次 give-many 代替 give。每件保留真实作者，并按数组顺序独立编号。创作者用非空数组交稿，标题和正文都是非空字符串。可以在 JSON 位置传 `-` 从标准输入读取。单稿 give 不会猜测正文是否是一段多稿 JSON。

```sh
node experiments/native.mjs give-many ID AUTHOR ROUND '[{"title":"调用方","sample":"报价里空值改成零，同一笔未询价的订单现在能直接付款。"},{"title":"合并预览","sample":"两份改动各自通过，合并后状态写成大写，缓存仍按小写查，订单卡在处理中。"}]' --stay
```

整批同时入库。已有一件再一次交两件，收到的新增编号为 1-2 和 1-3，下一轮可以只引用 1-3。以实际回执为准。旧格式场次仍可回看及继续单稿，若返回旧场次不支持多稿，保留原场、改用单稿或另开新场。

## 两次去重

开工时，创作者要投入进一步制作、看见邻居或已有独立方向时，可先公开一句观察者能辨认的区别。回执包含先到的声明与标题。创作者自行决定是否转向。直接交稿也合法，不等待别人先填完表。

```sh
node experiments/native.mjs declare ID AUTHOR ROUND '拿旧版和新版回放同一笔订单，比较下游结算页的付款条件'
```

交稿后先展示首份。由受派子智能体比较已有作品，只有在用户实际判断、依赖的证据和可见结果上相同的才归到一起。单纯题材相同不够。用户明确保留的差异要展开。宿主只转交分组编号，保留所有原件。示例假定 1-1 和 1-3 确实同类。数组是本轮的完整语义分组，每组至少两件，不能重复或交叉。

```sh
node experiments/native.mjs group ID 1 '[["1-1","1-3"]]'
node experiments/native.mjs status ID 1
node experiments/native.mjs group ID 1 '[]'
```

## 改口、换题和停止

将「第二个」按用户实际看到的顺序映射到原稿 tag，不能把列表位置当作编号。若要保留组内第三件的局部，明确引用 1-3。原件和同题原话自动随修正发给每位接题者。只提问题时不调用 revise。用户没有新需求时不续写。

```sh
node experiments/native.mjs revise ID 1 '就看同一笔订单。别画面板，给我一段终端对照。' 1-3 --proxy --first
node experiments/native.mjs status ID 2
node experiments/native.mjs post ID 2 '模型升级前后，怎么一眼看出客服在承诺什么？' --proxy --first
node experiments/native.mjs end ID
node experiments/native.mjs status ID 1
```

冷启动若先从宿主消息交付，后续直接把被引用的完整原件交回受派创作者。不要捏造总线编号。结束后还可以只读查看，继续创作要另起场次并在宿主显式传递已选原件。关闭不删除本地材料，也不代表已终止所有模型计算。没有原生子智能体时说明缺少该能力，不以外部 CLI 替代。辅助命令见[专用手册](harness.md)。
