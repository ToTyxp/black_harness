import test from 'node:test';
import assert from 'node:assert/strict';
import {metrics} from '../benchmarks/report.mjs';
test('归组结果反算第三个方向出现时间，不把无第三稿或缺失费用记为零',()=>{
  const events=[];
  const push=(type,data={},round=1)=>events.push({type,data,project:'a',round,at:events.length});
  push('idea.published',{text:'实验'});
  for(const id of ['a','b','c','d']){
    push('request.started',{source:'example',purpose:'build'});
    push('request.finished',{source:'example'});
    push('prototype.ready',{item:{id,group:id},ms:events.length});
  }
  push('prototypes.grouped',{groups:{a:'a',b:'a',c:'c',d:'d'}});
  push('intent.updated',{text:'再试'},2);
  push('prototype.failed',{},2);
  const [one,two]=metrics(events);
  assert.equal(one.mode,'prototype');
  assert.equal(two.mode,'prototype');
  assert.equal(one.third,12);
  assert.equal(one.usage.example.tokens,null);
  assert.equal(one.groups,3);
  assert.equal(two.third,null);
  assert.equal(two.failed,1);
  assert.equal(two.ready,0);
});
test('改口时分别统计已发起的制作、已取消请求和进入验证后中止的作品',()=>{
  const base={project:'s',round:1,at:0};
  const event=(type,data={})=>({...base,type,data});
  const begun=()=>event('request.started',{source:'agy',purpose:'build'});
  const [r]=metrics([event('idea.published'),begun(),begun(),begun(),begun(),
    event('prototype.ready',{item:{group:'1'},ms:2}),
    event('prototype.failed',{phase:'probe'}),event('prototype.failed',{phase:'proposal'}),
    event('exploration.stopped'),event('request.failed',{cancelled:true})]);
  assert.equal(r.builds,4);
  assert.equal(r.cancelledRequests,1);
  assert.equal(r.stoppedBuilds,2);
  assert.equal(r.assessedBuilds,2);
  assert.equal(r.ready,1);
});
test('样品使用自身的制作、校验和归组事件，首份不等于网页首击',()=>{
  const events=[];
  const push=(type,data={})=>events.push({type,data,project:'demo',round:1});
  push('idea.published',{mode:'sample',text:'代码回放'});
  for(const [id,ms] of [['a',0],['b',8],['c',12],['d',20]]){
    push('request.started',{purpose:'sample',source:'agy'});
    push('sample.ready',{item:{id,group:id},ms});
  }
  push('request.started',{purpose:'sample',source:'agy'});
  push('sample.failed',{phase:'sample'});
  push('samples.grouped',{groups:{a:'a',b:'a',c:'c',d:'d'}});
  push('round.completed',{ms:31});
  const [r]=metrics(events);
  assert.equal(r.mode,'sample');
  assert.equal(r.ready,4);
  assert.equal(r.builds,5);
  assert.equal(r.assessedBuilds,5);
  assert.equal(r.failed,1);
  assert.equal(r.first,0);
  assert.equal(r.third,20);
  assert.equal(r.groups,3);
  assert.equal(r.grouped,true);
  assert.equal(r.complete,31);
});
test('无稿、提案失败和制作中止单独统计；保留停机后实际返回的取消回执',()=>{
  const events=[];
  const push=(type,data={})=>events.push({type,data,project:'demo',round:1});
  push('idea.published',{mode:'sample',text:'解释分歧'});
  push('request.started',{purpose:'proposal',source:'codex'});
  push('sample.failed',{phase:'proposal'});
  push('request.started',{purpose:'sample',source:'codex'});
  push('sample.failed',{phase:'sample'});
  push('request.started',{purpose:'sample',source:'codex'});
  push('exploration.stopped');
  push('request.failed',{cancelled:true});
  push('sample.ready',{item:{id:'late',group:'late'},ms:11});
  const [r]=metrics(events);
  assert.equal(r.first,null);
  assert.equal(r.third,null);
  assert.equal(r.complete,null);
  assert.equal(r.ready,0);
  assert.equal(r.groups,0);
  assert.equal(r.builds,2);
  assert.equal(r.failed,2);
  assert.equal(r.stoppedBuilds,1);
  assert.equal(r.assessedBuilds,1);
  assert.equal(r.cancelledRequests,1);
  assert.equal(r.usage.codex.requests,3);
});
test('同项目跨模式改口时只按本轮模式统计，旧项目的缺省模式不受其他项目影响',()=>{
  const events=[];
  const push=(round,type,data={},project='main')=>events.push({type,data,project,round});
  push(1,'idea.published',{mode:'sample',text:'我想看数据流'});
  push(1,'sample.ready',{item:{id:'a',group:'a'},ms:8});
  push(1,'idea.published',{text:'旧版软件'},'old');
  push(1,'prototype.ready',{item:{id:'b',group:'b'},ms:23},'old');
  push(2,'intent.updated',{mode:'prototype',text:'实际点开'});
  push(2,'prototype.ready',{item:{id:'c',group:'c'},ms:17});
  push(3,'intent.updated',{mode:'sample',text:'只看示意'});
  push(3,'sample.failed',{phase:'proposal'});
  push(3,'round.completed',{ms:20});
  push(4,'intent.updated',{text:'继续'});
  push(4,'sample.ready',{item:{id:'d',group:'d'},ms:10});
  const rows=metrics(events);
  assert.deepEqual(rows.map(r=>[r.mode,r.ready,r.first,r.failed]),[
    ['sample',1,8,0],['prototype',1,23,0],['prototype',1,17,0],
    ['sample',0,null,1],['sample',1,10,0]
  ]);
});
