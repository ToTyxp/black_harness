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
