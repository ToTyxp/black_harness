# 16 · 如果用户在第一稿前改了主意

上一次[中途改口](2026-12-12-15-reference-and-interruption.md)暴露出一个空档。所有作者都在创作时，总线能拒收过期作品，却腾不出空闲的作者。工作区工程基线为 `035c78a`，与已审隔离树 `95a23e5` 的实现和考卷相同。

## 取舍

在需要较长创作、还有空位且中途可能转向时，给一名真实原生作者只订阅中途转向的能力。第一轮仍有人直接接题，待命者此时不接。发布新一轮的瞬间，如果上轮已经有人领走、一份都还没交，才唤起待命者。用户已经看到稿件后的普通改口继续走直接路径。创作者仍自己决定表现形式。短题优先让各位独立创作，避免白白占用名额。

## 固定程序与模型各自承担什么

总线在发题事务中检查触发条件，隔离话题和轮次，按到达时间分配作品编号。待命者使用 `take ID AUTHOR --interrupt` 和 `give ID AUTHOR ROUND TITLE SAMPLE --standby`。只有收到新轮材料才开始创作。普通作者使用 take 和 --stay。详情见[公开契约](../event-producer-consumer.md)和[宿主手册](../cookbook/native.md)。

两组创作者均为 gpt-6.2-sol 低推理档。每场两名作者，起题时两人都接，或一人接一人待命。两边都先让模型做较重的工作。程序在约两秒后原样发布一条撤销长文、改要小样的代理反馈。在途生成可能继续消耗额度，试验不向底层模型发送强制取消。为了完整观察，到第二位归位后才发下一道题，取首稿时间时不加上这段等待。

## 时间与适用范围

两次对照都在每场用一对新的原生作者。首次先跑两位都接题的版本，再跑保留一人的版本。复测把顺序倒过来，两组都用 `035c78a`。第一组对照直交实现对应 `8411639`，待命条件在 `95a23e5` 的独立快照运行。所有题的实际撤回间隔为 2001 到 2004 毫秒。同样三个题目各重复两次，共六对比较。

| 题目 | 首次两位都接 | 首次一位待命 | 复测两位都接 | 复测一位待命 |
| --- | ---: | ---: | ---: | ---: |
| 实时转写 | 20.429 | 5.984 | 10.761 | 4.024 |
| 离线白板 | 20.037 | 6.161 | 11.247 | 4.278 |
| 发版恢复 | 19.380 | 3.436 | 11.307 | 3.117 |
| 各组三题中位数，秒 | 20.037 | 5.984 | 11.247 | 4.024 |

两次合计，每种方式各六次。发出修正到首份入库的中位数从 15.34 秒变为 4.15 秒。所有 12 个被打断的旧轮均为零稿。待命者每次发题前已登记，重活发出两秒后仍在待命名单中，收到改口后六次都最先交回新稿。直接路径的首份等待波动较大，不能把某个固定倍数当成性能保证。

计时来自程序记录的新一轮发题到第一件入库。派发原生作者、宿主显示、后续评审和用户看完的用时不在其中。上一轮零稿表示过期作品没有被接收，不等于原来的生成没有发生成本。没有美元回执。只有三种题，均为刻意在长任务前段改口的情况，不能外推为任意对话的速度。没有以更低的入库毫秒数推断用户更满意。

## 看样是否补上了想要的东西

独立原生子智能体事先写好代理起题、改口和隐去的验收条件。创作者只见前两者。首轮对照共 12 份作品按题打乱，不提供作者、耗时和批次，另一位原生评审分别核对「明说的改口」和「隐藏的全部条件」。它认可 12 份都回应了明说的部分，但只有 4 份符合全部隐藏条件。每组最早的三份中，两人直交组 2 份、保留待命组 1 份满足全部隐藏条件。复测时换独立评审并重新打乱，明说的要求仍为 12/12，隐藏条件仍为 4/12。复测最早三份中，两人直交组 1 份、保留待命组 2 份达到隐藏条件。合计两种安排的首份都只命中 3/6 次。速度改善没有证明模型更懂人。以下展示首轮作品与补充反馈。

### 实时转写

这位作者之前没有接长任务。改口后 5984 毫秒交回第一份，把用户手改的人名与后续识别的时间变化保留在同一句里。

```text
「周四下午跟小林碰一下……」
「周四下午跟晓琳碰一下……」〔你把“小林”改成“晓琳”〕
「周四下午跟晓琳碰一下……不，改到周五上午。」
「周五上午跟晓琳碰一下。」〔时间已更新〕
「周五上午跟晓琳碰一下。」〔识别定稿，保留你改的“晓琳”〕
```

### 离线白板

四份中只有一份把共同起点也画了出来，那份把「断网前」误写成了「冠前」。其他稿件展示了两边与合并结果。补一句「把断网前双方都看见的原图放进去」，原作者在宿主里直接交回下图。

```text
                     断网前 · 两人看到同一张白板
                        [订单]       [付款]
                          ╱              ╲
                         ▼                ▼
             你离线删掉「付款」       同事离线给「付款」接线
                 [订单]               [订单] ──────▶ [付款]
                         ╲                ╱
                          ▼              ▼
                     重连后 · 两人看到同一张白板
                        [订单] ┄┄┄┄┄┄ ○
                                       └─ 灰色虚线的空心末端
                                          原终点「付款」已删除
```

### 编程助手重启

四份都先查了发布平台，仍然没有直说会不会再发布一遍。补一句「让我在最后一行明确看见」，原作者在宿主回了下面五行。

```text
设想中，助手发出 v1.4.2 后电脑重启，本地还显示「发布中」。
醒来第一件事，它用版本号 v1.4.2 查询发布平台。
平台显示 v1.4.2 已发布，安装包校验值与本地记录一致。
助手补记「发布成功」和平台回执，继续做发布后的验证。
重启后又发了一次吗？没有。
```

后两次改稿是独立的宿主续派，通过原作者保留语境。它们验证可以用一句具体意见修正样品，不计入初次命中，也不算真实用户确认。实际没有编辑白板或发布任何软件。

## 复测材料

[完整的代理原话、改口、隐藏要求和 24 份原稿](../../benchmarks/native-interrupt-fixtures.json)按实际交付顺序保存。control 是两人都接题，variant 是一人接题另一人只等中途改口。cases 和 repeat 分别为首次和反序复测。explicit 与 full 均为评审模型判断，程序只重算数量和计时。

```sh
node --input-type=module - <<'NODE'
import {readFileSync} from 'node:fs'
import assert from 'node:assert/strict'
const {trials}=JSON.parse(readFileSync('benchmarks/native-interrupt-fixtures.json','utf8'))
for (const arm of ['control','variant']) {
  const all=trials.flatMap(t=>[t.cases[arm],t.repeat[arm]])
  assert.ok(all.every(c=>c.priorAccepted===0 && c.items.length===2))
  const first=all.map(c=>c.items[0]), items=all.flatMap(c=>c.items)
  const times=first.map(x=>x.ms).sort((a,b)=>a-b)
  const median=(times[2]+times[3])/2
  const full=xs=>xs.filter(x=>x.full).length
  console.log(arm,{times,median,explicit:items.filter(x=>x.explicit).length,full:full(items),firstFull:full(first)})
}
NODE
```

在本机可从原生会话 `ea0586575849`、隔离快照 `tmp/subject-95a23e53` 的 `a12e273f72e3`、反序复测 `57a9b20b1f10` 和 `7d1ff8876710` 查原始状态。临时场次不随仓库交付。每次开始前普通候场与待命名单合计两位。三次发题均用 post 开新题，约两秒后用 revise 原样追加修正，不引用之前的话题。下一题等本题两人收尾。真实模型响应不能逐字再现。

## 工程边界

工程基线 `035c78a` 的 npm test 通过 75 项，npm run test:browser 通过 7 组，宿主技能通过结构验证。相对实验底稿 `37d01b3` 的四项协议提交均已集成，隔离树 `95a23e5` 的 22 项原生测试通过，BBX 总审为 FRESH、PASS、意图一致。当前工作树的主仓 check-fast 通过，单独在已审工作树执行同一命令仍会在 check_repo_layout 报鱼群目录未登记。根目录 repo-layout.json 等既有登记修改未提交，和用户的其他原始改动一起保留，不算入鱼群工程。该差异影响干净检出的主仓验收。无 main 合入或推送。

## 仅检查本地总线的并发

在同一版本的隔离快照运行 Node.js 进程，以固定正文代替创作。每场普通接题人数分别为 4、12、32，都另有 2 个中途转向订阅。所有普通作者收到首轮后立即改口，旧稿全部返回 superseded。新轮分别为 6、14、34 个不冲突编号。这里没有运行 34 个真实模型。下列命令在鱼群目录执行，耗时受机器影响。

```sh
node --input-type=module - <<'NODE'
import {execFile} from 'node:child_process'
import {promisify} from 'node:util'
import {setTimeout as delay} from 'node:timers/promises'
import assert from 'node:assert/strict'
import {createNativeSession,openNativeSession} from './experiments/native-bus.mjs'
const cli=async(...args)=>JSON.parse((await promisify(execFile)(process.execPath,["experiments/native.mjs",...args],{timeout:25000})).stdout)
for(const size of [4,12,32]){
  const id=createNativeSession(),host=openNativeSession(id),start=Date.now()
  const names=Array.from({length:size},(_,i)=>"n"+i)
  const spare=Array.from({length:2},(_,i)=>"reserve"+i)
  const waiting=[...names.map(a=>cli("take",id,a)),...spare.map(a=>cli("take",id,a,"--interrupt"))]
  try{
    while((host.status().available.length!==size||host.status().standby.length!==2)&&Date.now()-start<12000)await delay(20)
    assert.equal(host.status().available.length,size)
    assert.equal(host.status().standby.length,2)
    const first=host.post({round:0,input:'一份需要时间的原始输入',source:'proxy'})
    const ordinary=await Promise.all(waiting.slice(0,size))
    const received=Date.now()-first.at
    assert.ok(ordinary.every(v=>v.round===1&&v.context[0].input==='一份需要时间的原始输入'))
    assert.equal(host.status().standby.length,2)
    const change=host.post({round:1,input:'只需要画出我的意思',revise:true,source:'proxy'})
    const reserve=await Promise.all(waiting.slice(size))
    const urgentMs=Date.now()-change.at
    assert.ok(reserve.every(v=>v.round===2&&v.context.length===2))
    const stale=await Promise.all(names.map(a=>cli("give",id,a,"1","旧方案","此稿不应接收")))
    assert.ok(stale.every(v=>v.status==="superseded"))
    const next=await Promise.all(names.map(a=>cli("take",id,a)))
    assert.ok(next.every(v=>v.round===2))
    const accepted=await Promise.all([...names,...spare].map(a=>cli("give",id,a,"2","归位","新稿"+a)))
    assert.equal(host.status(1).items.length,0)
    assert.equal(host.status(2).items.length,size+2)
    assert.equal(new Set(accepted.map(v=>v.tag)).size,size+2)
    console.log(JSON.stringify({size,spares:2,allRegistered:first.at-start,received,urgentMs,stale:stale.length,tags:accepted.length}))
  }finally{host.end();host.close()}
}
NODE
```
