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
function fixture({build=async()=>work,other,groups=async()=>'[]',inspect}={}){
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
  const curator=actor('sort',groups);
  const schools=[actor('fast',build)];
  if(other) schools.push(actor('other',other));
  const fleet={curator,schools,close:async()=>{}};
  const probe={inspect:inspect??(async()=>({action:'点开',before:{screen:'1',text:'点开'},after:{screen:'2',text:'证据'}}))};
  const policy={...settings,direct:1};
  const bus=createBus(file);
  const lab=createStudio({bus,fleet,probe,dir,policy});
  return {lab,bus,events:()=>readEvents(file),requests};
}
const start={type:'start',text:'我想读论文'};
test('宿主提供追问和原话，引用两份作品进入下一轮，账本可回放',async()=>{
  const {lab,events,requests}=fixture({other:prompt=>prompt.includes('不写代码')?proposal:work});
  const {project}=lab.submit(start);
  await lab.settle();
  const refs=lab.state().items.map(item=>item.id);
  assert.deepEqual(lab.state().items.map(i=>i.tag),['1-1','1-2']);
  assert.ok(!events().some(e=>e.data.purpose==='question'));
  lab.submit({type:'feedback',text:'第一个加上第二个的证据',answerTo:'怎样读？',project,round:1,refs});
  await lab.settle();
  const last=requests.findLast(([actor])=>actor==='fast')[1];
  for(const term of ['怎样读？',start.text,'第一个加上第二个的证据','1-1','1-2','<button']) assert.ok(last.includes(term));
  assert.deepEqual(events().reduce(projectState,emptyState()),lab.state());
  assert.equal(lab.state().items.length,4);
  lab.submit({type:'feedback',text:'沿用第一稿',project,round:2,refs:[refs[0]]});
  await lab.settle();
  assert.equal(lab.state().items.length,6);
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
  assert.throws(()=>lab.submit({...feedback,refs:['unknown']}),/作品/);
  assert.throws(()=>lab.submit({...feedback,answerTo:1}),/宿主追问/);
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
test('故障作品不进入页面，其他鱼仍可交付',async()=>{
  const fail=async()=>{throw new Error('模拟故障')};
  const {lab,events}=fixture({build:fail,other:prompt=>prompt.includes('不写代码')?proposal:work});
  lab.submit(start);
  await lab.settle();
  assert.equal(lab.state().items.length,1);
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
test('恢复已有实验不重复生成，能引用旧稿并继续回答',async()=>{
  const {lab,events}=fixture();
  const {project}=lab.submit(start);
  await lab.settle();
  const id=lab.state().items[0].id;
  const file=lab.artifact(id),dir=join(file,'..');
  const prompts=[];
  const schools=[{id:'again',source:'demo',model:'demo',async run(prompt){prompts.push(prompt);return {text:work}}}];
  const probe={inspect:async()=>({before:{screen:'a'},after:{screen:'b'}})};
  const replay=createStudio({dir,previous:events(),bus:createBus(join(dir,'log.jsonl')),fleet:{schools,close:async()=>{}},probe,policy:settings});
  assert.equal(replay.artifact(id),file);
  assert.equal(replay.state().round,1);
  assert.equal(prompts.length,0);
  replay.submit({type:'feedback',project,round:1,text:'保留按钮',refs:[id]});
  await replay.settle();
  assert.equal(prompts.length,1);
  assert.ok(prompts[0].includes('<button'));
  assert.equal(replay.state().items.at(-1).tag,'2-1');
});
test('看样模式不执行代码或调用网页验证，引用带回完整背景且允许改换形式',async()=>{
  const sample='试走|探索另一种未来|运行轨迹|两条时间线\n订单停在付款前。\n回到原点试第二遍，库存仍然在。';
  const {lab,events,requests}=fixture({
    build:prompt=>prompt.includes('产品发明者')?work:sample,
    inspect:async()=>{throw new Error('看样不该走浏览器')}
  });
  const {project}=lab.submit({...start,mode:'sample'});
  await lab.settle();
  const [item]=lab.state().items;
  assert.equal(item.form,'运行轨迹');
  assert.equal(item.tag,'1-1');
  assert.equal(lab.artifact(item.id),undefined);
  lab.submit({type:'feedback',project,round:1,refs:[item.id],text:'保留原点，换成两个人对话'});
  await lab.settle();
  assert.ok(requests.at(-1)[1].includes(item.sample));
  assert.equal(lab.state().items[1].tag,'2-1');
  assert.equal(lab.state().mode,'sample');
  assert.equal(events().filter(e=>e.type==='sample.ready').length,2);
  assert.deepEqual(events().reduce(projectState,emptyState()),lab.state());
  assert.throws(()=>lab.submit({type:'feedback',project,round:2,mode:'bad',text:'错误'}),/交付入口/);
});
test('相同主题下不同整幅画面均保留，重复样品只归组不选优',async()=>{
  const sample='家|远行的人|一封信|十年后回看\n桌上留着热汤，窗边是你惯坐的位置。';
  const {lab}=fixture({build:async()=>sample,other:async()=>sample,groups:async()=>'[]'});
  lab.submit({...start,mode:'sample'});
  await lab.settle();
  const [first,second]=lab.state().items;
  assert.equal(first.group,second.group);
  assert.notEqual(first.id,second.id);
});
