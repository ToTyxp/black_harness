# 15 · 改的是哪一份，谁能马上接住

工程基线 `8411639`，与隔离树 `33d3797` 的实现和测试逐字相同。宿主约定见 `b1bdc2c`。S3 代理试题由两位 gpt-6.2-sol 低档原生子智能体连续领取，第一位每轮直交一份，另一位可交多件。语义归组另请独立原生子智能体判断。每次都在当前宿主内派发，未调用辅助 CLI。输出是模拟的工程经历。

## 单稿、整批和被折叠的那份

第一轮，直交作者提交差旅签字问题 1-1。另一位作者一次交回转岗资格 1-2 和深圳机场到酒店的规则 1-3。独立原生判断认为 1-1 与 1-3 都要求读者辨认规则适用条件，1-2 则需要核实原文未涵盖的问题。写入 `[["1-1","1-3"]]` 后，展示组编号依次为 1-1、1-2、1-1。按原始编号点选 **1-3**。

第二轮，回执引用数组只有 1-3。两位作者都保留了机场到酒店和 22 点。第一位把缺少的条文标成空缺。第二位补了明确标为示例的条款，和「没有证据就写明空缺」仍有距离。第三轮明确给出两句原文和日期边界，两个样品都在五行以内，逐字保留给定句子并标明新版日期未知。以下为 3-2。

```text
$ 知识库问答「深圳出差，22 点从机场打车到酒店」
旧版 │ 2024-01-01 生效 │「机场至酒店凭票报销」
新版 │ 生效日期未知   │「22 点起机场至酒店须事前审批」
```

## 什么时候不能折叠

换到测试偶发失败的新题。从同一作者的两份原稿中仅引用 4-3。两份改稿都复现单跑 31 毫秒通过、整套等 2 秒失败。5-1 只保留一条前置，5-2 要有两条前置，任何一条单独出现都无法复现。判断下一步该查哪些条件的范围不同。独立评审返回空分组，两份分别保留。

```text
# 模拟终端记录。每行从新进程开始，按箭头顺序执行。
$ replay full-suite                         # 第 2 次：回调等满 2 秒，收到 0 条
$ replay callback                           # 31 毫秒收到 1 条，通过
$ replay remaining-prefix → callback        # 按原顺序删减前缀后，仍等满 2 秒，收到 0 条
$ replay flush_queue → pause_worker → callback  # 剩余前缀：5/5 失败，均收到 0 条
$ replay flush_queue → callback             # 删 pause_worker：5/5 通过
$ replay pause_worker → callback            # 删 flush_queue：5/5 通过
# 本轮删减保留了这两条及原顺序。失败机制仍待查。
```

## 中途改口时的空档

第 6、8 轮请求长文，第 7、9 轮都在约两秒后撤回，转为要图。第 6、8 轮各零稿入库，第 7 轮首图到达需要 18.750 秒。原生总线能拒收迟到的长文，无法让模型立刻停止已经开始的计算。

第 9 轮额外有一位已登记候场的作者。本机临时探针只用公开 status 和 take，观察到本轮为续题、上一轮无稿且当前轮无稿时才给它取件。这位作者在 5.407 秒交稿，原先两位分别在 20.750 和 21.032 秒交稿。额外作者保留了关键分叉和 31 毫秒，在图底又多附了一行说明。最快到达不能当作严格满足输出要求。以下是第 9 轮最后到达的 9-3。

```text
回调试验（每次都在新进程内按箭头顺序执行）
├─ 两条前置  flush_queue → pause_worker → callback ── 5/5 失败，均收到 0 条
├─ 缺一条
│  ├─ 缺 pause_worker  flush_queue → callback ─────── 5/5 通过
│  └─ 缺 flush_queue   pause_worker → callback ────── 5/5 通过
└─ 单跑      callback ──────────────────────────────── 31 毫秒收到 1 条，通过
```

这只是同一场内两次有先后顺序的观察，后一次多了一位原生作者，复用了话题和上下文。临时探针没有原子决定「当时谁正忙」的能力，不能进入主路径。下一步要用总线内的原子条件替代探针，检验普通发题不抢、已有稿后的正常反馈不抢、被中断的在制轮才接，另换题测试。

## 输入和时间

| 轮 | 引用 | 代理试题原话 | 逐件入库毫秒 |
| --- | --- | --- | --- |
| 1 | 新题 | 我们那个知识库问答，明明把公司的文档都喂进去了，有时候回答得特别像那么回事，我还是不敢拿来用。 | 5624 / 8618 / 8618 |
| 2 | 1-3 | 只保留我点的这个机场到酒店的场景，还是深圳、22 点。我最怕的是旧规定和新规定都搜到了，它自己挑了一份就告诉我答案，能不能把打架的那两句话摆在一起？ 只要一段终端记录，标出生效日期。没有证据就写明空缺，别替我判能不能报。 | 4574 / 6204 |
| 3 | 2-1 | 只用下面给出的两条模拟资料，原句一个字不改，不要添加新条款或假设日期。输出 5 行以内，保持终端对照。旧版，2024-01-01 生效：「机场至酒店凭票报销」。新版，生效日期未知：「22 点起机场至酒店须事前审批」。 | 3778 / 4617 |
| 4 | 新题 | 我们有几条自动化测试特别邪门，自己跑好好的，跟着一大堆测试一起跑就偶尔挂掉。 第一眼我只想看见这次失败的样子，每份控制在 90 字左右。 | 3887 / 5950 / 5950 |
| 5 | 4-3 | 保留这条回调测试的真实感，整套两秒没收到，单跑 31 毫秒收到。我想知道是哪几条先跑过才会把它弄坏。用一小段终端复现，给我看为什么只剩这个前置条件。别把猜测当成根因。 | 5202 / 6705 |
| 6 | 5-2 | 保留两个前置和每行新进程的条件。我想看解决方案的完整设计，写篇长文。 | 零稿 |
| 7 | 5-2 | 上一句关于写长文的要求作废。还是只想看概念图。直接画出两个前置、缺一条、单跑的分叉。保持已有事实和 31 毫秒，不要在图外解释。 | 18750 / 20458 |
| 8 | 5-2 | 保留两个前置和每行新进程的条件。我想看解决方案的完整设计，写篇长文。 | 零稿 |
| 9 | 5-2 | 上一句关于写长文的要求作废。还是只想看概念图。直接画出两个前置、缺一条、单跑的分叉。保持已有事实和 31 毫秒，不要在图外解释。 | 5407 / 20750 / 21032 |

第 6 到第 7 轮间隔为 2069 毫秒，第 8 到第 9 轮间隔为 2073 毫秒。所有时间从本轮发题开始，不含首次派发、宿主展示或评审等待。第 1、4 轮各有两件同批入库。没有美元回执。原始场次只存在于本机忽略目录，`node tmp/subject-33d3797/experiments/native.mjs status 691c6c5cd097 5` 可在该试验快照仍在时回看。

## 可复现的程序验证

多稿协议启用后重放[冻结输入](../../benchmarks/native-alignment-fixtures.json)，包括 90 份作品、84 次语义归组替换、30 次先第三件再第一件的原文引用。分别检查真实作者、包内顺序、分组代表、原件内容和引用顺序。只校验模型已经给出的分组能否准确表达，不重新生成语义标记。

```sh
node --input-type=module - <<'NODE'
import {readFileSync} from "node:fs"
import assert from "node:assert/strict"
import {createNativeSession,openNativeSession} from "./experiments/native-bus.mjs"
const {cases,arms}=JSON.parse(readFileSync('benchmarks/native-alignment-fixtures.json'))
const id=createNativeSession(),bus=openNativeSession(id)
let round=0, count=0, votes=0,refs=0
for (const c of cases) for(const k of Object.keys(arms)){
  const {items,reviews}=c.panels[k]
  assert.equal(items.length,3)
  assert.equal(reviews.length,k==='a'?6:2)
  assert.equal(new Set(reviews.map(r=>r.judge)).size,reviews.length)
  round=bus.post({round,input:c.prompt,source:'proxy'}).round
  if(k==='e'||k==='f'){
    const author=items[0].author
    await bus.take(author)
    const receipt=bus.giveMany({round,author,items:items.map(({sample},i)=>({title:'同批原稿 '+(i+1),sample}))})
    assert.deepEqual(receipt.tags,[1,2,3].map(i=>round+'-'+i))
    assert.deepEqual(bus.status().items.map(x=>x.author),[author,author,author])
    count+=3
  }else for(const [i,item] of items.entries()){
    let {author,sample}=item
    await bus.take(author)
    assert.equal(bus.give({author,sample,title:'代理样品 '+(i+1),round}).tag,round+'-'+(i+1))
    count++
  }
  for(const r of reviews) {
    const groups=r.groups.map(g=>g.map(n=>round+'-'+n))
    bus.group({round,groups})
    assert.deepEqual(bus.status().semanticGroups,groups)
    const tags=bus.status().items.map(x=>x.group)
    for (const [i,g] of tags.entries()){
      const members=r.groups.find(row=>row.includes(i+1))??[i+1]
      assert.equal(g,round+'-'+Math.min(...members))
    }
    votes++
  }
  const tags=[round+'-3',round+'-1']
  round=bus.post({round,revise:true,input:c.revision,refs:tags,source:'proxy'}).round
  const t=await bus.take('witness')
  assert.deepEqual(t.context[1].refs.map(x=>x.sample),[items[2].sample,items[0].sample])
  refs++
}
bus.end()
bus.close()
console.log({id,count,votes,refs})
NODE
```
