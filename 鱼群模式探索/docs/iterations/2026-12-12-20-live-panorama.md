# 20 · 把两层反馈接进同一场真实创作

四个代理轮次来自三场本机试验。第一场基于 `9bb59f4`，后两场基于 `1f692de`。每场派出两名原生创作者，另由一名原生报告员独立判断。均为 gpt-6.2-sol 低推理档。未用普通进程冒充三位原生作者。样品只表达设想，没有操作真实业务系统。试验内容和相对耗时冻结在[回放材料](../../benchmarks/panorama-live.json)，不包括私有运行流水。

## 用户轮次和内部批次

代理题面给一位经常担心 AI 编程助手跑偏的开发者。首批两位作者各交四件，只覆盖了开工、暂停、事前限制和交稿后识别偏移。报告员指出偏移已经落地时如何保住验收结果仍未展示。主控只把这一空白作为机器判断追加，原始输入和用户轮次保持不变。

第二批两位原作者各交两件。有的作者锁定验过的案例后局部修复，有的从通过验收的提交在副本接续。再往下取决于开发者在意什么，主控停止追加。在共 12 件中，审阅者保护了三条少数证据。

发布前故意删去 1-11 的关键句。程序拒绝了该稿，报告仍为空。补正后让两个进程同时发布，只有一份获得 canDeliver，另一份明确拒绝。只读回看与结束后回看都没有新的授权。

下一句代理反馈引用 1-12、1-9，并显式带上已展示报告的编号。新轮次从第一批开始。两位作者都把同一订单的前后证据放到眼前，原来关于批量导入的例子没有串入。以下是当时 2-3 的原稿。

> 用原件 1-12 的账单做法。把订单 #417 的同一份快照分别交给改前、改后的版本，点一次「开收据」。两张收据都显示商品 ¥100.00、税 ¥6.00、实付 ¥106.00。接着翻同一笔收据的入账记录：改前写入税款 ¥6.00、运费 ¥0.00，改后写入税款 ¥0.00、运费 ¥6.00。两次实付一样，报税时归属已变。

## 实测等待和局限

| 场景 | 首件入库 | 收齐这轮 | 取得唯一交付许可 | 可见字符 / 逐份字符 |
| --- | ---: | ---: | ---: | ---: |
| 编程助手偏移，含一次追加 | 8.16 秒 | 35.32 秒 | 119.05 秒 | 385 / 1322 |
| 同一订单继续改口，四件短稿 | 6.56 秒 | 7.00 秒 | 158.82 秒 | 186 / 630 |
| 老项目接手，一批十件 | 9.96 秒 | 11.69 秒 | 58.73 秒 | 283 / 1147 |
| AI 调试，一批十件 | 9.85 秒 | 10.38 秒 | 42.45 秒 | 332 / 1082 |

从已候场发题算到实际写入或发布，包含主控调度、模型生成、检查、校订和测试操作。第一个轮次含故意无效和并发交付试验，第二个轮次尝试了多种压缩写法。后两场的题目、提示和调度时机不同，不能据此换算加速倍数。没有测到用户屏幕上的呈现时间或美元费用。上一段表格属于系统观测，所有时间都不是裸模型速度。

第二轮提交前的可读稿有 223 字符。要求再压短后，判断只剩下“查分录”。186 字符虽达压缩目标，却弱于一段直接的 2-3 对照。用户明确只要一段证据时，直交原稿更合适。不能为了达标而填充原件、砍掉关键状态或把一段话强塞进表格。

调试题暴露了真实的交接问题。主控看见待交文件存在就读取，当时是 332 字符，较原稿减少 69.32%。报告员后来确认的最终稿有 316 字符，较原稿减少 70.79%。保留最初发出的版本，不能把后来更短的草稿偷偷换进去。后续以报告员明确交回的可见版本为核对对象，检查内容和实际阅读量再发布。

## 复核

下列命令从固定原件重走公开入口，创建隔离本机场次，不调用生成模型。它核对多位作者收到相同原话和原件、内部补探不增加用户轮数、报告编号正确、每轮只有一个交付许可。历史竞态和耗时不能通过顺序回放重现，并发测试另由门外考卷承担。

```sh
node --input-type=module - <<'NODE'
import {readFileSync} from 'node:fs'
import assert from 'node:assert/strict'
import {createNativeSession,openNativeSession} from './experiments/native-bus.mjs'
const trials=JSON.parse(readFileSync('benchmarks/panorama-live.json','utf8'))
let bus,prev,grants=0
for (const t of trials) {
  const {input,source,round,refs,items,draft}=t
  if (!refs) bus=openNativeSession(createNativeSession({panorama:true}))
  const feedback=refs?{revise:true,refs,reportId:prev.reportId}:{}
  bus.post({round:round-1,input,source,...feedback})
  for (const {wave,seen,novel,action,reason,pins} of t.waves) {
    let context
    const batch=items.filter(x=>x.wave===wave)
    for(const author of new Set(batch.map(x=>x.author))){
      const task=await bus.take(author)
      assert.equal(task.wave,wave)
      if(context)assert.deepEqual(task.context,context)
      context=task.context
      assert.equal(context.length,round)
      assert.equal(context.at(-1).input,input)
      if(refs){
        assert.equal(context.at(-1).reportId,prev.reportId)
        assert.deepEqual(context.at(-1).refs.map(x=>x.sample),
          refs.map(tag=>prev.items.find(x=>x.tag===tag).sample))
      }
      const parts=batch.filter(x=>x.author===author)
      const record=bus.giveMany({round,wave,author,items:parts.map(({title,sample})=>({title,sample}))})
      assert.deepEqual(record.tags,parts.map(p=>p.tag))
    }
    bus.checkpoint({round,wave,seen,novel,action,reason,pins})
  }
  const snapshot=bus.status()
  assert.equal(snapshot.phase,'sealed')
  assert.equal(snapshot.items.length,items.length)
  const sent=bus.publishReport({round,draft})
  assert.equal(sent.canDeliver,true)
  grants++
  assert.throws(()=>bus.publishReport({round,draft}))
  const reread=bus.getReport(round)
  assert.equal(reread.canDeliver,false)
  assert.equal(reread.markdown,sent.markdown)
  if(refs)assert.equal(bus.getReport(round-1).markdown,prev.markdown)
  if(t!==trials[0]){bus.end();bus.close()}
  prev=sent
}
console.log({grants})
NODE
```
