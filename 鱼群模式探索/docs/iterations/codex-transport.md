# 2026-12-12 · Codex 常驻连接、换题和中断

S3 原型打样的运行条件探针。基线为 `dd03d10` 上的初版适配器与 `73e709c` 上的未提交修订版，后者的 `experiments/cli/codex.mjs` 内容摘要为 `bd19a34c8157`（SHA-256 前缀）。环境为 Node 26.12.1、Codex CLI 0.177.3、`gpt-6.3-astra` 低推理档与 Fast。这里只测生成短文本和中断，不计入产品原型的通过率与交付时间。

## 问题与取舍

同一条鱼要连续接题，既要避免把上一题带进下一题，又要随时停止旧任务。采用 [App Server](https://developers.openai.com/codex/app-server/) 的 stdio 常驻进程，每次请求用一个独立临时线程。首次启动先建空线程，后续请求现场开新线程，在终态后退订。共用对话会引入上文，逐题重启进程又会重复支付启动时间。

只允许文本输出，禁用命令、插件、浏览器、图像、子代理和搜索工具，逐项关闭继承的 MCP 服务。实验中单传空表仍观察到 MCP 启动通知。配置仅作用于本次进程和线程。遇到权限申请、工具事件、权限回执不符或取消未确认，停止该进程并标记 `closed`。真实网络连接由本机已登录的 CLI 自身建立，生成模型没有工作区写权限。

## 固定算法与真实模型分开看

`node --test tests/codex.test.mjs` 的 14 项协议测试全部通过。测试替身核对分页、限制条件、上下文标识、并发拒绝、增量过滤、中断、关闭、异常及越权事件。它们不发起模型请求。

下表每行是一次独立观测。启动从调用 `start` 开始，到空线程就绪为止。响应从 `run` 到返回为止，含退订时间。中断从触发 `abort` 到收到拒绝为止，另列等待时间。未取得实际美元账单。

| 样本 | 可复现的检查 | 真实生成与计时 |
| --- | --- | --- |
| 初版连续四题 | 回显随机值，换题回答 EMPTY，收到首段后中断，再回 READY | 四个检查均满足。首个 18.851 秒，第二个 4.002 秒，第四个 4.503 秒。第三个从提交到中断共 14.995 秒 |
| 文本专用角色 | 相同短句 READY 的输入量 | 初版 10049 个输入 token，显式指定基础与开发者指令的试验版 6599 个，最终仅指定基础指令的工作区样本 7451 个。各一次，无法据此归因速度 |
| 修订版一次全程复测 | 回显、换题、中断、恢复 | 前两题 14.769 秒和 22.018 秒通过。第三题首段到达前触及探针 60 秒总限时，主动关闭进程，第四题未测 |
| 单独测取消 | 首段前和首段后取消，各一次，再回 READY | 分别等待 252 和 4409 毫秒，中断确认耗时 3 和 2 毫秒，均保持可用。下一题 4.050 秒通过 |
| 同时对照两种工作目录 | 新建两个空目录，各请求一次相同短句 READY | 系统临时目录启动 101 毫秒、响应 8.325 秒、输入 6592 个 token。工作区临时目录启动 100 毫秒、响应 7.051 秒、输入 7454 个 token |

集成方独立调用同型号制作原型时曾收到 `workspace routing discovery failed`。目录对照未复现该异常，不能据此推断原因。启动最快的一次仅说明本地连接已就绪。模型真实生成耗时波动明显，选型需要以同题、同条件、可操作原型的实测结果为准。保留独立线程和真中断，后续逐项记录失败，不添加自动重试。

## 复现目录对照

从本工作区运行以下命令。它调用两次已登录的真实模型，临时目录仅在为空时移除。账号需可访问受测型号，CLI 需具备自身运行数据库与模型服务的访问权限。

```bash
mkdir -p tmp
node --input-type=module <<'JS'
import { createCodex } from './experiments/cli/codex.mjs'
import { mkdtempSync, rmdirSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
await Promise.all([join(tmpdir(), 'swarm-codex-'), 'tmp/codex-isolated-'].map(async prefix => {
  const cwd = mkdtempSync(prefix)
  const w = createCodex({ cwd, model: 'gpt-6.3-astra', effort: 'low', fast: true, closeGraceMs: 3000 })
  try {
    const t0 = Date.now()
    await w.start()
    const t1 = Date.now()
    const reply = await w.run('Only answer with the exact string READY.', { signal: AbortSignal.timeout(60000) })
    console.log(prefix, t1 - t0, Date.now() - t1, reply.text === 'READY', reply.usage)
  } finally {
    await w.close()
    rmdirSync(cwd)
  }
}))
JS
```
