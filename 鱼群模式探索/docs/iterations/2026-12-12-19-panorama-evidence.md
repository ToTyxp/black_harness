# 19 · 压缩时，哪些区别必须原样留下

[第 18 轮的计划](2026-12-12-18-panorama-protocol.md)把编号覆盖和语义保留分开。本轮交付[十道题的全景报告及分组原件](samples/panorama/README.md)。报告投影 `589e5e6` 和度量工具 `a9c86e0` 对应隔离工程 `e28cf9b` 和 `014f959`。原稿和评审都是原生子智能体的模拟材料，未让用户逐份打分。

## 使用同一批原稿比较

C1 至 C6 每题 15 件，依次取自[前次冻结材料](../../benchmarks/native-alignment-fixtures.json)的 a、b、d、e、f 组。N1 至 N4 是另外一名原生子智能体独立起草的未公开问题。新题生成前冻结题面、隐藏关注点和后续改口。仅发题面。原生创作者两位 gpt-6.2-sol、一位 gpt-6-luna，均用低推理档。每人每题一次提交四件，题间换题，按实际到达顺序编号。没有以用户的后续改口去评判第一稿是否值得存在。

| 代理试题 | 原件 | 方向 | 逐件读 | 去重后读 | 全景报告 | 较逐件减少 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| [C1 知识库的回答能照做吗](samples/panorama/C1.md) | 15 | 5 | 1739 | 1211 | 466 | 73.20% |
| [C2 成功页之后，东西去哪了](samples/panorama/C2.md) | 15 | 6 | 1732 | 1396 | 505 | 70.84% |
| [C3 一行改动，哪里会坏](samples/panorama/C3.md) | 15 | 6 | 1724 | 1146 | 504 | 70.77% |
| [C4 单跑过，整批偶尔挂](samples/panorama/C4.md) | 15 | 4 | 1739 | 311 | 456 | 73.78% |
| [C5 评审到底定了什么](samples/panorama/C5.md) | 15 | 5 | 1671 | 994 | 453 | 72.89% |
| [C6 复核先看 AI 改了哪几格](samples/panorama/C6.md) | 15 | 5 | 1613 | 750 | 475 | 70.55% |
| [N1 开发时做英文版](samples/panorama/N1.md) | 12 | 5 | 1527 | 1030 | 410 | 73.15% |
| [N2 长篇写到一半](samples/panorama/N2.md) | 12 | 6 | 1335 | 1109 | 371 | 72.21% |
| [N3 整理历年报名表](samples/panorama/N3.md) | 12 | 6 | 1397 | 1041 | 404 | 71.08% |
| [N4 选区里试改稿](samples/panorama/N4.md) | 12 | 5 | 1354 | 1131 | 393 | 70.97% |
| 合计 | 138 | 53 | 15831 | 10119 | 4437 | 71.97% |

程序按非空白 Unicode 码点统计。对照的逐份和直接去重都只算样品正文。完整报告计入标题、表头、Markdown 符号、判断和未决分歧。题面和按需展开的原件不属于主动陈列正文。共 138 份逐稿、89 份去重代表和 10 页报告。每页都达到至少 70% 的目标。C4 是直接去重更短的一题，三件代表仅需 311 个字符，报告用了 456 个字符，增加了跨机制比较。用户如果只想立刻看具体一稿，可以直交。

## 失败与修正

| 处理方式 | 报告非空白字符数 | 预标差异可见数 | 观察 |
| --- | ---: | ---: | --- |
| 首次只读题面和原件 | 5041 | 8/20 | 用“分库复跑”代替了验证结果，读者无法知道冲突是否真的消失 |
| 独立审阅者先看全批，提示罕见证据 | 4418 | 14/20 | 行为大都保留下来，仍可能漏掉谁指定、最后由谁确认 |
| 另一名编辑逐件反查 | 4594 | 16/20 | 还有四处遗漏，例如工单弹出确认条件后全量一格依旧待决 |
| 预标区别作为保护句交给编辑，再独立看正文 | 4437 | 20/20 | 保留连续原句，程序查出处，独立评审再看具体动作和结果 |

每题预先标记两处最可能影响判断的差异，随原始直接去重组一起冻结。前三次编辑看不到这些标记。采用保护句后，编辑明确看到的是受保护的短句，必须与其来源一同保留。最终 20/20 检验的是标记能否传递，不能声称模型自己发现了全部重要差异。标注者也可能漏掉真正关心的事。标记差异和猜中隐藏需求是两个问题。

每轮独立评审按题打乱三个视图，去掉版本名、来源、时间和评分，只凭实际看见的正文判断预标项。报告有表格，可能由外观推断交付方式。各批评审使用相同预标口径，但人员和推理有波动。逐稿和直接去重四次都是 20/20。最终报告除了 20 条检查还复核实际角色与顺序，纠正了填表人查制度被写成审核人查制度、把报名写成到访等归属问题，按最终正文重新验证。保留全部来源映射不代表每一个细节都能在一页内看见。

## 计时口径

四道新题从候场完毕发题到首包 / 末包入库分别为 7958 / 18332、8696 / 9836、7896 / 9178 和 8136 / 8207 毫秒。原生创作场次为本地 `ef21ea204b75`。这里不计报告编写和消费时间。旧题是历史重放，没有把产生旧稿的成本视为零。宿主没有返回可核对的真实美元账单。没有测到真人阅读用时或真实标注准确度。

## 离线复核

[输入及最终语义草稿](../../benchmarks/panorama-cases.json)里每题带原件、去重组、关键标记和原生判断。[阶段档案](../../benchmarks/panorama-judgments.json)保留早期报告正文、预标差异与各视图的独立判断。下面从公开命令复算，不调用模型。再次运行不会改变原来评审的意见。

```sh
node --input-type=module - <<'NODE'
import {readFileSync} from 'node:fs'
import assert from 'node:assert/strict'
import {execFileSync} from 'node:child_process'
const read=name=>JSON.parse(readFileSync('benchmarks/'+name+'.json','utf8'))
const inputs=read('panorama-cases')
const marks=read('panorama-judgments')
const out=JSON.parse(execFileSync(process.execPath,['benchmarks/panorama.mjs','benchmarks/panorama-cases.json'],{encoding:'utf8'}))
assert.equal(inputs.length,10)
assert.equal(out.cases.length,inputs.length)
let n=0
for(const [i,c] of inputs.entries()){
  const report=out.cases[i],audit=marks[i]
  assert.equal(report.id,c.id)
  assert.equal(audit.id,c.id)
  assert.equal(report.coverage.total,c.items.length)
  assert.ok(report.reading.compression>=0.70)
  assert.deepEqual(c.pins,audit.preselected.map(({tag,must})=>({tag,text:must})))
  const card=readFileSync('docs/iterations/samples/panorama/'+c.id+'.md','utf8')
  assert.ok(card.includes(report.markdown))
  const tags=report.directions.flatMap(d=>d.refs)
  assert.equal(tags.length,c.items.length)
  assert.deepEqual(new Set(tags),new Set(c.items.map(x=>x.tag)))
  for(const row of c.items)assert.ok(card.includes('**'+row.tag+'**\n\n> '+row.sample.replaceAll('\n','\n> ')))
  for(const p of c.pins){
    const section=[...report.directions,report.judgment,report.highlight,report.tension]
    assert.ok(section.some(x=>x.refs.includes(p.tag)&&(x.example??x.text).includes(p.text)))
    assert.ok(report.markdown.includes(p.text))
    n++
  }
}
console.log('可见保护句',n,out.total.reading,out.total.coverage)
for (const stage of ['first','second','third','release']) {
  const panel=['individual','deduplicated','panorama'].map(k=>marks.flatMap(m=>m[stage].verdicts[k]).filter(t=>t.pass).length)
  console.log(stage,panel)
}
NODE
```
