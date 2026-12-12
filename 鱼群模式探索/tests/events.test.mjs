import test from 'node:test';
import assert from 'node:assert/strict';
import { appendFileSync, mkdtempSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { createBus, readEvents, emptyState, projectState } from '../experiments/events.mjs';

const origin = {project:'books', round:1, by:'user'};
const log = () => join(mkdtempSync(join(tmpdir(),'swarm-events-')),'log.jsonl');
test('独立订阅、不可变消息、重入时有序广播', () => {
  const file=log(), bus=createBus(file), seen=[];
  const off=bus.subscribe('idea.published', e=>{
    assert.ok(Object.isFrozen(e.data));
    bus.publish('proposal.declared',{...origin, by:'fish'},{title:'连线'});
  });
  bus.subscribe('*',e=>seen.push(e.type));
  bus.publish('idea.published', origin, {text:'看论文'});
  off();
  bus.publish('idea.published', {...origin,project:'two'}, {text:'第二题'});
  assert.deepEqual(seen,['idea.published','proposal.declared','idea.published']);
  assert.deepEqual(readEvents(file).map(x=>x.seq),[1,2,3]);
});
test('一条订阅报错仍同时送达，不能向残行追加', () => {
  const file=log(), bus=createBus(file);
  let received=false;
  bus.subscribe('*',()=>{throw new Error('模拟失败')});
  bus.subscribe('*',()=>{received=true});
  assert.throws(()=>bus.publish('idea.published',origin), AggregateError);
  assert.ok(received);
  appendFileSync(file,'{');
  assert.throws(()=>createBus(file),/末行/);
});
test('重放和在线等价，旧稿和停止后的结果不能覆盖试用', () => {
  const file=log(), bus=createBus(file), second={...origin,round:2};
  let state=emptyState();
  bus.subscribe('*', e=>{state=projectState(state,e)});
  bus.publish('idea.published',origin,{text:'阅读'});
  bus.publish('prototype.ready',origin,{item:{id:'a',round:1,group:'a'}});
  bus.publish('feedback.received',origin,{text:'找争议'});
  bus.publish('intent.updated',second);
  bus.publish('prototype.ready',origin,{item:{id:'late'}});
  bus.publish('prototype.ready',second,{item:{id:'b',round:2,group:'b'}});
  bus.publish('prototypes.grouped',second,{groups:{a:'x',b:'c'}});
  bus.publish('exploration.stopped',second,{message:'停'});
  bus.publish('prototype.ready',second,{item:{id:'late2'}});
  assert.equal(state.status,'stopped');
  assert.deepEqual(state.items.map(i=>i.group),['a','c']);
  assert.deepEqual(readEvents(file).reduce(projectState,emptyState()),state);
});
