import test from 'node:test';
import assert from 'node:assert/strict';
import {mkdtempSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {createStudio} from '../experiments/studio.mjs';
import {settings} from '../experiments/settings.mjs';
import {createBus,readEvents,emptyState,projectState} from '../experiments/events.mjs';

const proposal='书架|读不完|点开|找到冲突';
const work=proposal+'\n<html><button data-try>点开</button></html>';
function fixture({question=async()=>'卡在哪里？',build=async()=>work,other,groups=async()=>'[]',inspect}={}){
  const dir=mkdtempSync(join(tmpdir(),'fish-')),file=join(dir,'events.jsonl');
  const requests=[];
  function actor(id,generate){
    return {id,source:'fake',model:'fake',run:async(prompt,opts)=>{
      requests.push([id,prompt]);
      const text=await generate(prompt,opts);
      opts.onDelta(text);
      return {model:'fake',text,usage:null};
    }};
  }
  const guide=actor('ask',(prompt,opts)=>prompt.includes('二维数组')?groups(prompt,opts):question(prompt,opts));
  const schools=[actor('fast',build)];
  if(other) schools.push(actor('other',other));
  const fleet={guide,schools,close:async()=>{}};
  const probe={inspect:inspect??(async()=>({action:'点开',before:{screen:'1',text:'点开'},after:{screen:'2',text:'证据'}}))};
  const policy={...settings,direct:1};
  const bus=createBus(file);
  const lab=createStudio({bus,fleet,probe,dir,policy});
  return {lab,bus,events:()=>readEvents(file),requests};
}
const start={type:'start',text:'我想读论文'};
test('追问不阻塞作品；引用、点位和原话进入下一轮，账本投影一致',async()=>{
  const {promise,resolve}=Promise.withResolvers();
  const {lab,bus,events,requests}=fixture({question:()=>promise});
  const ready=Promise.withResolvers();
  bus.subscribe('prototype.ready',ready.resolve);
  const {project}=lab.submit(start);
  await ready.promise;
  const id=lab.state().items[0].id;
  assert.equal(lab.state().question,'');
  resolve('怎样读？');
  await lab.settle();
  lab.submit({type:'feedback',text:'这里显示反例',project,round:1,id,point:{x:0.5,y:0.7}});
  await lab.settle();
  const last=requests.findLast(([actor])=>actor==='fast')[1];
  for(const term of ['怎样读？',start.text,'这里显示反例','"x":0.5','<button']) assert.ok(last.includes(term));
  assert.deepEqual(events().reduce(projectState,emptyState(settings.examples)),lab.state());
  assert.equal(lab.state().items.length,2);
  lab.submit({type:'feedback',text:'沿用第一稿',project,round:2,id});
  await lab.settle();
  assert.equal(lab.state().items.length,3);
});
test('开工能看见已有声明，交付把同类归组但不丢版本',async()=>{
  const gate=Promise.withResolvers();
  const {lab,bus,requests,events}=fixture({
    other:async prompt=>{if(prompt.includes('不写代码')){await gate.promise;return proposal}return work;},
    groups:async()=>'[[0,1]]'
  });
  bus.subscribe('proposal.declared',e=>{if(e.by==='fast')gate.resolve()});
  lab.submit(start);
  await lab.settle();
  const calls=requests.filter(([by])=>by==='other');
  assert.ok(calls.at(-1)[1].includes('总线上已声明'));
  assert.ok(events().some(e=>e.data.duplicateOf==='fast'));
  assert.equal(lab.state().items.length,2);
  assert.equal(new Set(lab.state().items.map(i=>i.group)).size,1);
  assert.ok(events().some(e=>e.type==='prototypes.grouped'));
});
test('停止、改口和换题不接纳旧稿，拒绝过期指令和错误引用',async()=>{
  const deferred=Promise.withResolvers();
  const {lab}=fixture({build:async()=>deferred.promise});
  const {project}=lab.submit(start);
  const feedback={type:'feedback',project,round:1,text:'只看反例'};
  assert.throws(()=>lab.submit({...feedback,id:'unknown'}),/作品/);
  assert.throws(()=>lab.submit({...feedback,point:{x:1,y:0.5}}),/标记/);
  lab.submit(feedback);
  assert.throws(()=>lab.submit(feedback),err=>err.status===409);
  lab.submit({type:'stop',project,round:2});
  assert.equal(lab.state().status,'stopped');
  lab.submit({type:'start',text:'学习'});
  deferred.resolve(work);
  await lab.settle();
  assert.equal(lab.state().items.length,1);
  assert.equal(lab.state().idea,'学习');
  assert.throws(()=>lab.submit(feedback),err=>err.status===409);
});
test('故障作品不进入页面，主控故障不影响接收有效稿件',async()=>{
  const fail=async()=>{throw new Error('模拟故障')};
  const {lab,events}=fixture({question:fail,build:fail,other:prompt=>prompt.includes('不写代码')?proposal:work});
  lab.submit(start);
  await lab.settle();
  assert.equal(lab.state().items.length,1);
  assert.ok(events().some(e=>e.type==='question.failed'));
  assert.match(lab.state().message,/没能提出追问/);
  assert.ok(events().some(e=>e.type==='prototype.failed'));
  const empty=fixture({inspect:fail}).lab;
  empty.submit(start);
  await empty.settle();
  assert.equal(empty.state().items.length,0);
  assert.match(empty.state().message,/没有可操作/);
});
test('无效归组给出可见说明，下一轮清空',async()=>{
  const {lab}=fixture({other:prompt=>prompt.includes('不写代码')?proposal:work,groups:async()=>'[[0,10]]'});
  lab.submit(start);
  await lab.settle();
  assert.match(lab.state().message,/未完成相似性/);
  assert.equal(lab.state().items.length,2);
  assert.equal(lab.submit(start).message,'');
  await lab.close();
});
