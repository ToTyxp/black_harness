# 2026-12-12 · agy 热进程能否在用户改口后立即接下一条

## 问题和取舍

S3 原型打样需要随时撤回旧请求，还要避免上一条鱼的想法进入下一次生成。假设是进程常驻，每轮建立独立 ACP 会话后就能同时满足这两点。若每次重启 CLI，还需再次等待握手和登录检查。沿用同一会话则会携带历史。本次只测传输边界，尚未在这些方案间比较实际原型质量。

## 实测

本机 Node 26.12.1、agy 1.5.29，使用 `agy models` 给出的 `gemini-4-hydrogen-low`。从 [agy 适配器](../../experiments/cli/agy.mjs) 的 `start()` 或 `run()` 调用开始计时，直到 Promise 完成或拒绝，单位为毫秒。两次复测各复用一个进程。建会话包含登录、首个空会话和模型选择，生成用时包含服务端等待、推理和会话关闭。

| 操作 | 第一次 | 收尾后复测 | 观察结果 |
|---|---:|---:|---|
| 启动至首会话就绪 | 3945 | 4630 | 选中指定模型和 Low 档 |
| 发随机串，请求回显 | 2867 | 2965 | 回显相同，流式文本拼接等于最终返回 |
| 新会话问前一条随机串 | 2685 | 3006 | 两次返回 `NONE` |
| 第 300 毫秒取消生成长诗 | 306 | 304 | 抛出 `AbortError`，进程仍可用 |
| 第四个独立会话 | 2893 | 2963 | 返回 `PONG`，随后正常关闭 |

两轮中三条完成请求的输入 Token 分别为 10153 / 11003 / 10984 和 10153 / 11003 / 10986，输出 Token 分别为 9 / 22 / 3 和 8 / 22 / 3。取消请求的计费、实际美元和上游何时停止推理均未知。一个更早的独立空会话探针在已有进程上用 7 毫秒完成 `session/new`。该数字仅含建会话这一条 RPC。

## 算法和模型的界面

固定逻辑按目录中的模型家族选最低公开推理档，在 [ACP 会话](https://agentclientprotocol.com/protocol/session-setup) 中核对模型、档位和审批模式。仅转发当前会话的回答文本，拒绝 ACP 权限申请，看到工具事件就取消，并在每轮结束时关闭会话。取消超出调用方设定的宽限或确认关闭会话失败时，整个 worker 退出。上层决定后续怎样处理。

模型生成回显、回答与原型正文。随机串测试只观察两次行为，不能据此推断模型永远不会记住信息。独立会话的确定性证据来自每次使用新会话 ID、关闭旧会话及丢弃其他会话消息的契约测试。

[CLI 进程参数](https://antigravity.google/docs/cli/reference/) 在 `acp` 子命令之前传入临时 `--settings`，配置严格审批和[资源拒绝规则](https://antigravity.google/docs/permissions/)。工作目录使用[空工具角色](https://antigravity.google/docs/subagents/?app=cli)，不修改用户的全局设置。探针中模型曾自述能看到若干 MCP 工具名称，因此不承诺工具定义从底层提示词中消失。正常生成探针未观察到工具调用。

## 复验入口

离线运行 `node --test tests/agy.test.mjs`，十项公开契约测试覆盖选档、进程复用、跨会话丢弃、拒绝工具、拒绝并发、取消和异常收尾。两组真实结果使用以下步骤复现，需已登录 agy 且相同模型仍可用，会消耗真实额度。该命令在鱼群工作区执行。

```bash
mkdir -p tmp/agy-probe
node --input-type=module <<'JS'
import { createAgy, listAgyModels } from './experiments/cli/agy.mjs'
import { randomUUID } from 'node:crypto'
const candidate = (await listAgyModels()).find(c => c.model === 'gemini-4-hydrogen-low')
const worker = createAgy({ cwd: 'tmp/agy-probe', ...candidate, closeGraceMs: 3500 })
const marker = randomUUID().slice(0, 8)
const turns = [
  'No tools at all. Respond only with this exact secret: ' + marker,
  'No tools. If I provided a secret in a previous message in this conversation, reply only with that secret. Otherwise reply ONLY: NONE',
  'No tools. Respond with a 200 line poem about flowers.',
  'Do not call tools. Return exactly PONG',
]
try {
  const start = performance.now()
  await worker.start()
  console.log('start', Math.round(performance.now() - start))
  for (const [i, prompt] of turns.entries()) {
    const ctrl = new AbortController()
    const t = performance.now()
    const timer = setTimeout(() => ctrl.abort(), i === 2 ? 300 : 22000)
    const chunks = []
    try {
      const result = await worker.run(prompt, { signal: ctrl.signal, onDelta: text => chunks.push(text) })
      console.log(i, Math.round(performance.now() - t), result.text.trim(), result.text === chunks.join(''), result.usage)
    } catch (error) {
      if (i !== 2 || error.name !== 'AbortError') throw error
      console.log(i, Math.round(performance.now() - t), error.name, worker.closed)
    } finally { clearTimeout(timer) }
  }
} finally { await worker.close() }
JS
```

## 结论和下一步

采用常驻 ACP 加独立会话。具备指定模型、流式响应和主动取消能力，当前没有切换到 print 模式的依据。接下来以首个可操作原型的实际等待时间比较不同模型。若用户反馈后重新生成速度仍受建会话拖累，再重新评估会话组织方式。
