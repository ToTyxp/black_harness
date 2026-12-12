# 受派创作者的可选 CLI 工具

综合看样先看[全景报告手册](panorama.md)，点名立即看原件时用[直交手册](native.md)。以下命令仅供受派的创作者在鱼群工作区按需使用。用户只需留在当前对话里。命令会向配置的 CLI 发送用户原话、必要的反馈和指定原稿。不要带入无关会话、凭据或私人文件。命令返回的编号只在该辅助会话有效。

## 从一句话开始

```bash
node experiments/swarm.mjs show '我想做个帮我读论文的东西。'
```

立即保存回执中的 session、round 和 cursor。把下文的 SESSION、ROUND、CURSOR 替换成实际值。原话可用 `-` 从标准输入读取。默认不打断用户问问题。能直接呈现就先陈列完整猜想。样品粗略即可，无需完成任务。

```bash
node experiments/swarm.mjs wait SESSION CURSOR
node experiments/swarm.mjs status SESSION
```

wait 有变化或达到等待时限就返回。只在 running 时继续等，使用返回的新 cursor。没变时不重复打扰用户。看样时直接呈现 sample 正文、form 和必要说明，有 audio 时可附上试听。不要对用户推荐或追问。仅当明确要求软件交互时使用 start 或反馈末尾加 --as=prototype；末尾加 --as=sample 可切回。网页路径中，initial、preview 是首次操作前后的绝对截图路径，url 直达可操作原型。浏览器需要连接同一台机器的回环地址。组内保留每件作品，不能照到达顺序替用户选优。

## 回答、引用与改口

```bash
node experiments/swarm.mjs feedback SESSION ROUND '先看两篇论文的证据冲突。'
node experiments/swarm.mjs feedback SESSION ROUND '保留第二个的对照方式，加入第一个的高亮。' 1-2 1-1
node experiments/swarm.mjs status SESSION 1
```

每次调用反馈后用新的 round。编号来自真实交付，用户说“第二个”时，先按实际展示顺序解析，再传其 tag。有歧义时保留可能的指向，不代选。未引用稿件时不带编号。不发送无关的整个原型目录。原型内的输入、滚动、选中项不会回传，局部修改靠用户描述或用户提供的截图对齐。

## 停止与恢复

```bash
node experiments/swarm.mjs stop SESSION ROUND
node experiments/swarm.mjs close SESSION
node experiments/swarm.mjs reopen SESSION
```

stop 取消当前轮未完成的请求，已交付作品继续可用。close 结束整个会话并收回链接，按用户意图使用。超过控制命令空闲时限也会关闭。reopen 从本机记录恢复作品并获取新链接，不重跑旧请求；下一次反馈会重新准备执行器。不使用旧挂载的 cursor。查询历史时 viewing 为正在看的轮次，round 仍是最新轮次。

## 预热和排障

已明确要并行看样、尚未发题时可以 `node experiments/swarm.mjs warm`。它只准备执行器，不启动浏览器。首次看样用 `node experiments/swarm.mjs show-from SESSION '原话'`。

状态为 done 且无作品时，核对 failures 和 message。启动、提案、制作和验证是不同阶段。超时、认证异常、模型不可用或工具请求不能当作空白原型。记录公开入口、条件、预期和实际影响。用户未改口时不自动重跑失败请求。
