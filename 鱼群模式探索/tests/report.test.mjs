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
