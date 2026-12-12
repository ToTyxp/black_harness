import test from 'node:test';
import assert from 'node:assert/strict';
import {randomBytes} from 'node:crypto';
import {mkdirSync,readFileSync} from 'node:fs';
import {join} from 'node:path';
import {fileURLToPath} from 'node:url';
import {execFile} from 'node:child_process';
import {promisify} from 'node:util';
import {settings} from '../experiments/settings.mjs';
import {createSession} from '../experiments/session.mjs';
import {serveControl,pathFor} from '../experiments/control.mjs';
import {openProbe} from '../experiments/probe.mjs';

const entry=fileURLToPath(new URL('../experiments/swarm.mjs',import.meta.url));
const cli=async(...args)=>JSON.parse((await promisify(execFile)(process.execPath,[entry,...args],{cwd:'/'})).stdout);
test('宿主命令可等第一份、引用两份、打断、关闭与重挂，不生成额外追问',async t=>{
  const session=randomBytes(6).toString('hex');
  const dir=pathFor(session);
  mkdirSync(dir,{recursive:true,mode:0o700});
  const policy={...settings,schools:['agy','codex'],direct:2};
  const requests=[];
  let boots=0;
  const hold=Promise.withResolvers();
  async function openFleet(){
    boots++;
    const schools=['方向 A','方向 B'].map((label,index)=>({run:async(prompt,{signal})=>{
      requests.push(prompt);
      if(index===1 && !prompt.includes('结合')) await hold.promise;
      if(prompt.includes('停在这里'))await new Promise(resolve=>signal.addEventListener('abort',resolve,{once:true}));
      const text=label+'|问题|点击|变化\n<html><button data-try onclick="this.textContent=\'反例\'">'+label+'</button></html>';
      return {text};
    }}));
    return {schools,curator:{run:async()=>({text:'[[0,1]]'})},close:async()=>{}};
  }
  const server=await serveControl(session,()=>createSession({dir,session,policy,openFleet,openProbe}));
  t.after(server.shutdown);
  assert.equal((await cli('status',session)).status,'idle');
  const start=await cli('begin',session,'想做学习工具');
  const first=await cli('wait',session,String(start.cursor));
  assert.equal(first.items.length,1);
  assert.equal(first.items[0].tag,'1-1');
  assert.match(await (await fetch(first.items[0].url)).text(),/方向 A/);
  hold.resolve();
  async function finish(current){
    while(current.status==='running') current=await cli('wait',session,String(current.cursor));
    return current;
  }
  const finished=await finish(first);
  assert.equal(finished.items.length,2);
  assert.equal(finished.items[0].group,finished.items[1].group);
  assert.equal(boots,1);
  await assert.rejects(cli('feedback',session,'1','试试','1-3'),/编号不存在/);
  const second=await cli('feedback',session,'1','结合两个方向','1-2','1-1','--answer-to','先试什么？');
  assert.equal(second.round,2);
  await assert.rejects(cli('feedback',session,'1','过期了'),/已经变更/);
  const end=await finish(second);
  assert.equal(end.items.length,2);
  assert.match(requests.at(-1),/先试什么？/);
  assert.match(requests.at(-1),/【1-2 方向 B】[\s\S]*【1-1 方向 A】/);
  const next=await cli('feedback',session,'2','停在这里');
  assert.equal(next.round,3);
  assert.equal((await cli('stop',session,'3')).status,'stopped');
  assert.equal((await cli('status',session,'1')).items.length,2);
  const original=readFileSync(join(dir,'events.jsonl'),'utf8');
  await cli('close',session);
  await assert.rejects(fetch(first.items[0].url));
  assert.equal((await cli('status',session)).status,'closed');
  const reopened=await cli('reopen',session);
  t.after(async()=>{await cli('close',session)});
  assert.equal(reopened.status,'stopped');
  assert.deepEqual((await cli('status',session,'1')).items.map(i=>i.tag),['1-1','1-2']);
  assert.equal(readFileSync(join(dir,'events.jsonl'),'utf8'),original);
  assert.equal(boots,1);
});
test('外部命令拒绝无效会话和缺少轮次的反馈',async()=>{
  await assert.rejects(cli('status','../bad'),/会话标识/);
  await assert.rejects(cli('start',''),/请输入/);
});
test('非软件题不启动浏览器，跨形式改口和重挂保留原样品',async t=>{
  const session=randomBytes(6).toString('hex'),dir=pathFor(session);
  mkdirSync(dir,{recursive:true,mode:0o700});
  let browsers=0;
  const requests=[];
  const policy={...settings,schools:['agy'],direct:1};
  const openFleet=()=>({
    schools:[{async run(prompt){
      requests.push(prompt);
      const text=prompt.includes('产品发明者')
        ?'剧场|重演|点开|重来\n<html><button data-try onclick="this.textContent=\'重来\'">开始</button></html>'
        :'剧场|重演|听觉场景|一夜两次抵达\n夜班车进站，乘客走进雨里。第二遍钟声响起，乘客留在了车上。\n拍谱：咚·哒·';
      return {text};
    }}],close:async()=>{}
  });
  const server=await serveControl(session,()=>createSession({
    dir,session,policy,openFleet,openProbe:async p=>{browsers++;return openProbe(p)}
  }));
  t.after(server.shutdown);
  async function done(snapshot){
    while(snapshot.status==='running')snapshot=await cli('wait',session,String(snapshot.cursor));
    return snapshot;
  }
  const draft=await done(await cli('show-from',session,'我想听一场没有对白的重逢'));
  assert.equal(browsers,0);
  assert.equal(draft.mode,'sample');
  const [s]=draft.items;
  assert.ok(s.sample.includes('乘客'));
  assert.equal(s.url,undefined);
  assert.ok(readFileSync(s.audio).length>44);
  const clicked=await done(await cli('feedback',session,'1','让我按一下重演','1-1','--as=prototype'));
  assert.ok(requests[1].includes(s.sample));
  assert.equal(browsers,1);
  assert.equal((await fetch(clicked.items[0].url)).status,200);
  const third=await done(await cli('feedback',session,'2','还是看场景','2-1','--as=sample'));
  assert.equal(third.mode,'sample');
  assert.ok(requests[2].includes('data-try'));
  await cli('close',session);
  const restored=await cli('reopen',session);
  t.after(async()=>{await cli('close',session)});
  assert.equal(restored.items[0].sample,third.items[0].sample);
  assert.equal((await cli('status',session,'1')).items[0].audio,s.audio);
});
