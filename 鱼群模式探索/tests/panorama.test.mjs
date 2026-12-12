import test from 'node:test';
import assert from 'node:assert/strict';
import {buildPanorama} from '../experiments/panorama.mjs';

function fixture(){
  const items=['1-9','1-1','1-2','1-3','1-4'].map(tag=>({tag,title:'样稿',sample:'原件正文 '+tag,wave:1}));
  const draft={
    title:'填表复核',
    judgment:{text:'可能要优先检查权限。',refs:['1-1']},
    highlight:{text:'一次改动影响两处。',refs:['1-4','1-9']},
    tension:{text:'是否先确认？',refs:['1-2','1-3']},
    directions:[
      {name:'冲突',example:'遇到歧义暂停',basis:'裁决理由',refs:['1-2'],relevance:0.75},
      {name:'合计',example:'差额标红',basis:'校验理由',refs:['1-3'],relevance:0.55},
      {name:'回看',example:'点开原件',basis:'追溯理由',refs:['1-4','1-9'],relevance:0.9},
      {name:'授权',example:'越权时拦截',basis:'权限理由',refs:['1-1'],relevance:1}
    ]
  };
  return {items,draft};
}
const order=input=>buildPanorama(input).directions.map(d=>d.name);

test('相关性优先，按与全部已选方向的最大相似度扣分，保留单稿和负分方向',()=>{
  const input=fixture();
  assert.deepEqual(order(input),['授权','回看','冲突','合计']);
  input.draft.similarities=[['1-4','1-1',1]];
  assert.deepEqual(order(input),['授权','冲突','合计','回看']);
  input.draft.directions[1].relevance=0.4;
  assert.deepEqual(order(input),['授权','冲突','回看','合计']);
  input.draft.similarities.push(['1-2','1-3',1]);
  input.draft.directions[1].relevance=0.55;
  assert.deepEqual(order(input),['授权','冲突','回看','合计']);
  input.draft.directions[2].relevance=0;
  assert.deepEqual(order(input),['授权','冲突','合计','回看']);
});

test('同分按方向中最早收到的原件破局，保留草稿引用顺序和原始内容',()=>{
  const input=fixture();
  for(const d of input.draft.directions)d.relevance=0;
  const before=structuredClone(input);
  const report=buildPanorama(input);
  assert.deepEqual(input,before);
  assert.deepEqual(report,JSON.parse(JSON.stringify(report)));
  assert.deepEqual(report.coverage,{total:5,tags:input.items.map(i=>i.tag)});
  assert.deepEqual(report.directions,[2,3,0,1].map(i=>input.draft.directions[i]));
  for(const key of ['title','judgment','highlight','tension'])assert.deepEqual(report[key],input.draft[key]);
  assert.deepEqual(report.unfinished,[]);
  assert.doesNotMatch(report.markdown,/未完成/);
  assert.deepEqual(buildPanorama(input),report);
});

test('标题和表格保持单行，媒体原样展示，归组依据、分数和编号留在回溯数据中',()=>{
  const input=fixture();
  input.draft.title='填表|复核\r\n记录';
  input.draft.directions[2].name='回|看\n凭证';
  input.draft.directions[2].example='金额\\|日期\r逐个点开';
  input.draft.media={text:'```js\nthrow Error("示意")\n```\n\n![流程](./图.svg)',refs:['1-9']};
  input.draft.similarities=[['1-2','1-3',0.123]];
  input.unfinished=['coral','reef'];
  const report=buildPanorama(input);
  const {markdown}=report;
  assert.ok(markdown.startsWith('### 填表\\|复核 记录 · 5 份探索，4 种方向\n'));
  const rows=markdown.split('\n').filter(line=>line.startsWith('|'));
  assert.equal(rows.length,6);
  assert.equal(rows[3],String.raw`| 回\|看 凭证 | 金额\\\|日期 逐个点开 | 2 |`);
  for(const key of ['judgment','highlight','tension','media'])assert.ok(markdown.includes(input.draft[key].text));
  assert.match(markdown,/2 位作者未完成/);
  assert.doesNotMatch(markdown,/1-\d|理由|0\.123|0\.75|原件正文/);
  assert.deepEqual(report.media,input.draft.media);
  assert.deepEqual(report.similarities,input.draft.similarities);
  assert.deepEqual(report.unfinished,input.unfinished);
});

test('拒绝空原件、重复编号、无效作者和缺失或重叠的主归属',()=>{
  const {items,draft}=fixture();
  for(const bad of [null,[],[...items,items[0]],...['title','tag','sample'].map(key=>[{...items[0],[key]:' '},...items.slice(1)])])
    assert.throws(()=>buildPanorama({items:bad,draft}));
  for(const unfinished of [null,'a',[' '],[2]])assert.throws(()=>buildPanorama({items,draft,unfinished}));
  for(const patch of [{title:' '},{extra:true},{directions:[]},{directions:draft.directions.slice(1)}])
    assert.throws(()=>buildPanorama({items,draft:{...draft,...patch}}));
  for(const patch of [{name:''},{example:' '},{basis:null},{refs:[]},{refs:['1-4']},
    {refs:['1-4','2-1']},{refs:['1-4','1-9','1-2']},{refs:['1-9','1-9','1-4']}]){
    const input=fixture();
    Object.assign(input.draft.directions[2],patch);
    assert.throws(()=>buildPanorama(input));
  }
});

test('每个判断与可选媒体都须有正文和本轮不重复的引文',()=>{
  const {items,draft}=fixture();
  for(const key of ['judgment','highlight','tension','media']){
    for(const bad of [null,{text:'',refs:['1-2']},...[undefined,[],'1-2',['2-1'],['1-2','1-2']].map(refs=>({text:'判断',refs}))])
      assert.throws(()=>buildPanorama({items,draft:{...draft,[key]:bad}}),key);
  }
});

test('相似度只接受方向首编号的唯一无序对，两种分数均须在闭区间内',()=>{
  const {items,draft}=fixture();
  const pair=['1-4','1-1',0];
  for(const similarities of [null,{},[[]],[pair,pair],[pair,['1-1','1-4',1]],
    [['1-4','1-4',0]], [['1-1','1-9',0]], [['1-1','2-3',0]], [[...pair,0]]])
    assert.throws(()=>buildPanorama({items,draft:{...draft,similarities}}));
  for(const score of [NaN,Infinity,-Infinity,-0.001,1.001,'0',null,undefined]){
    assert.throws(()=>buildPanorama({items,draft:{...draft,similarities:[['1-1','1-2',score]]}}));
    const input=fixture();
    input.draft.directions[0].relevance=score;
    assert.throws(()=>buildPanorama(input));
  }
});
