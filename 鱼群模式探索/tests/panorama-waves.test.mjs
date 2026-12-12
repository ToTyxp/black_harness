import {test} from 'node:test';
import assert from 'node:assert/strict';
import {execFile} from 'node:child_process';
import {readFileSync} from 'node:fs';
import {promisify} from 'node:util';
import {fileURLToPath} from 'node:url';
import {createNativeSession,openNativeSession} from '../experiments/native-bus.mjs';
import {settings} from '../experiments/settings.mjs';

const cliPath=fileURLToPath(new URL('../experiments/native.mjs',import.meta.url));
async function cliInput(input,...args){
  const run=promisify(execFile)(process.execPath,[cliPath,...args],{cwd:'/',timeout:5000});
  run.child.stdin.end(input);
  return JSON.parse((await run).stdout);
}
const cli=(...args)=>cliInput(undefined,...args);
const works=[{title:'甲',sample:'  第一份\n'},{title:'乙',sample:'第二份'}];
const review={round:1,wave:1,seen:[],novel:[],action:'expand',reason:'  尚缺另一种体验\n'};
function fixture(t,id=createNativeSession({panorama:true})){
  const open=readOnly=>{
    const bus=openNativeSession(id,{...settings,nativeFirstMs:1000,nativePollMs:5,nativeStandbyMs:500},readOnly);
    t.after(bus.close);
    return bus;
  };
  return {id,host:open(false),fish:open(false),view:open(true)};
}

test('同轮续派保留整包、声明和用户原话，旧批迟稿与冒领不消耗新批资格',async t=>{
  const {host,fish,view}=fixture(t);
  const input='  街角\n';
  host.post({round:0,input,source:'user'});
  const first=await fish.take('a');
  assert.equal(first.wave,1);
  assert.equal(first.phase,'collecting');
  assert.deepEqual(first.items,[]);
  const grant={round:1,wave:1,author:'a'};
  fish.declare({...grant,text:'室内'});
  await fish.take('slow');
  const seen=fish.giveMany({...grant,items:works}).tags;
  assert.deepEqual(seen,['1-1','1-2']);
  assert.throws(()=>fish.give({...grant,...works[0]}),/已经交稿/);
  const next=fish.take('a');
  const waiting=view.wait(1,2);
  const expanded=host.checkpoint({...review,seen,novel:['1-2']});
  assert.equal(expanded.wave,2);
  const state=await waiting;
  const task=await next;
  assert.equal(task.wave,2);
  assert.equal(task.focus,review.reason);
  assert.deepEqual(task.context,[{round:1,input,source:'user',refs:[]}]);
  assert.deepEqual(task.items,state.items);
  assert.deepEqual(task.waves,state.waves);
  assert.deepEqual(task.neighbors,works.map(({title},i)=>({tag:seen[i],title})));
  const [one,two]=task.waves;
  assert.equal(one.at,state.at);
  assert.ok(one.endedAt>=one.at);
  assert.equal(two.at,one.endedAt);
  assert.deepEqual(one.novel,['1-2']);
  assert.deepEqual(one.seen,seen);
  assert.deepEqual(one.unfinished,['slow']);
  assert.equal(one.action,'expand');
  assert.throws(()=>fish.give({...grant,wave:2,author:'slow',...works[0]}),/未领取/);
  assert.throws(()=>fish.declare({...grant,text:'迟报'}),/批次/);
  assert.equal(fish.give({...grant,...works[0]}).status,'superseded');
  assert.equal(fish.giveMany({...grant,author:'slow',items:works}).status,'superseded');
  await assert.rejects(fish.take('a'),/重复领取/);
  assert.equal((await fish.take('slow')).wave,2);
  const again={...grant,wave:2};
  fish.declare({...again,text:'街上'});
  assert.throws(()=>fish.declare({...again,text:'重复'}),/已经声明/);
  assert.deepEqual(fish.giveMany({...again,items:works}).tags,['1-3','1-4']);
  assert.deepEqual(view.status().items.map(i=>[i.tag,i.wave]),[['1-1',1],['1-2',1],['1-3',2],['1-4',2]]);
  const refs=['1-4','1-1'],feedback='\n  改成傍晚  ';
  host.post({round:1,input:feedback,revise:true,refs,source:'user'});
  const revised=await fish.take('a');
  assert.equal(revised.wave,1);
  assert.equal(revised.focus,undefined);
  assert.deepEqual(revised.items,[]);
  assert.deepEqual(revised.declarations,[]);
  assert.deepEqual(revised.context,[...first.context,{round:2,input:feedback,source:'user',
    refs:[{tag:'1-4',...works[1]},{tag:'1-1',...works[0]}]}]);
  assert.deepEqual((await fish.take('slow')).context,revised.context);
  assert.equal(fish.give({...again,author:'slow',...works[1]}).status,'superseded');
  assert.equal(fish.give({...grant,round:2,...works[0]}).tag,'2-1');
  assert.equal(view.status(1).waves[1].action,'superseded');
  assert.deepEqual(view.status(1).waves[1].unfinished,['slow']);
});

test('严格核对整轮到稿顺序与本批增量，拒绝评审期间到稿、错批和重放',async t=>{
  const {host,fish,view}=fixture(t);
  host.post({round:0,input:'街景'});
  await fish.take('a');
  const claim={round:1,author:'a'};
  for(const wave of [undefined,null,0,1.5,'1',2]){
    assert.throws(()=>fish.declare({...claim,wave,text:'方向'}));
    assert.throws(()=>fish.give({...claim,wave,...works[0]}));
    assert.throws(()=>fish.giveMany({...claim,wave,items:works}));
  }
  const seen=fish.giveMany({...claim,wave:1,items:works}).tags;
  const before=view.status();
  for(const bad of [{seen:[]},{seen:seen.toReversed()},{seen:['1-1','1-1']},{seen:undefined},
    {novel:null},{novel:['1-2','1-2']},{novel:['2-1']},{action:'guess'},{reason:'  \n'},
    {reason:3},{round:2},{wave:2},{wave:undefined}]){
    assert.throws(()=>host.checkpoint({...review,seen,...bad}));
    assert.deepEqual(view.status(),before);
  }
  await fish.take('late');
  fish.give({round:1,wave:1,author:'late',...works[0]});
  assert.throws(()=>host.checkpoint({...review,seen}),/seen/);
  seen.push('1-3');
  host.checkpoint({...review,seen,novel:['1-3']});
  assert.throws(()=>host.checkpoint({...review,seen}),/批次/);
  assert.throws(()=>host.checkpoint({...review,wave:2,seen,novel:['1-3']}),/novel/);
  assert.equal(view.status().wave,2);
});

test('连续空增量提前停止，冷场可封存，封存后只候下一轮或结束',async t=>{
  const {host,fish,view}=fixture(t);
  host.post({round:0,input:'冷场'});
  await fish.take('slow');
  host.checkpoint(review);
  await fish.take('slow');
  await fish.take('other');
  const waiting=view.wait(1);
  host.checkpoint({...review,wave:2});
  const sealed=await waiting;
  assert.equal(sealed.phase,'sealed');
  assert.equal(sealed.wave,2);
  assert.match(sealed.waves.at(-1).stopReason,/连续/);
  assert.deepEqual(sealed.items,[]);
  assert.deepEqual(sealed.unfinished,['slow','other']);
  const next=fish.take('slow');
  assert.deepEqual(view.status().available,['slow']);
  host.post({round:1,input:'换题'});
  assert.equal((await next).round,2);
  host.checkpoint({...review,round:2,action:'finish'});
  assert.deepEqual(view.status().items,[]);
  const pending=fish.take('new');
  host.end();
  assert.equal((await pending).status,'ended');
});

test('封存早于领取时，普通候场保留，未消费的转向不会在追加批次触发',async t=>{
  const {host,fish,view}=fixture(t);
  assert.equal(view.status().panorama,true);
  host.post({round:0,input:'第一题'});
  await fish.take('a');
  const reserve=fish.take('reserve',{interrupt:true});
  host.post({round:1,input:'中途换题'});
  host.checkpoint({...review,round:2});
  assert.deepEqual(view.status().standby,['reserve']);
  await fish.take('a');
  fish.give({round:2,wave:2,author:'a',...works[0]});
  const waiting=fish.take('a');
  host.post({round:2,input:'第三题'});
  host.checkpoint({...review,round:3,action:'finish'});
  assert.deepEqual(view.status().available,['a']);
  assert.deepEqual(view.status().unfinished,[]);
  host.post({round:3,input:'第四题'});
  assert.equal((await waiting).round,4);
  host.end();
  assert.equal((await reserve).status,'ended');
});

test('新增方向打断连续空批，最多追加两批，封存后交稿、声明和分组不改原件',async t=>{
  const {host,fish,view,id}=fixture(t);
  host.post({round:0,input:'原题'});
  const seen=[];
  for(const wave of [1,2,3]){
    await fish.take('a');
    await fish.take('late');
    const {tag}=fish.give({round:1,wave,author:'a',...works[0]});
    seen.push(tag);
    if(wave===3)host.group({round:1,groups:[seen]});
    host.checkpoint({...review,wave,seen,novel:wave===1?[]:[tag]});
  }
  const sealed=view.status();
  assert.equal(sealed.phase,'sealed');
  assert.equal(sealed.wave,3);
  assert.match(sealed.waves.at(-1).stopReason,/追加/);
  assert.deepEqual(sealed.unfinished,['late']);
  const grant={round:1,wave:3,author:'late'};
  assert.equal(fish.give({...grant,...works[1]}).status,'superseded');
  assert.throws(()=>fish.declare({...grant,text:'方向'}),/封存/);
  assert.throws(()=>host.group({round:1,groups:[]}),/封存/);
  assert.throws(()=>host.checkpoint({...review,wave:3,seen}),/封存/);
  assert.deepEqual(view.status(),sealed);
  host.end();
  const file=new URL('../tmp/native/'+id+'/native.db',import.meta.url);
  const before=readFileSync(file);
  const history=await cli('status',id,'1');
  assert.deepEqual(history.items,sealed.items);
  assert.deepEqual(history.waves,sealed.waves);
  assert.deepEqual(await cli('wait',id,'1','3'),history);
  assert.deepEqual(readFileSync(file),before);
});

test('CLI 显式批次、标准输入与并发评审，整包和迟稿均可续领',async t=>{
  const {id}=await cli('open','--panorama');
  const {host,fish,view}=fixture(t,id);
  await cli('post',id,'0','原话','--user');
  await fish.take('a');
  await fish.take('late');
  for(const args of [['declare',id,'a','1','窗边'],['give',id,'a','1','甲','一'],
    ['give-many',id,'a','1',JSON.stringify(works)]]){
    await assert.rejects(cli(...args),/wave/);
    await assert.rejects(cli(...args,'--wave=1','--wave=1'));
  }
  await cli('declare',id,'a','1','窗边','--wave=1');
  const next=cliInput(JSON.stringify(works),'give-many',id,'a','1','-','--wave=1','--stay');
  const first=await view.wait(1,1);
  assert.deepEqual(first.items.map(i=>i.sample),works.map(w=>w.sample));
  const body=JSON.stringify({seen:['1-1','1-2'],novel:['1-1'],action:'expand',reason:'补充探索'});
  const advance=['checkpoint',id,'1','1'];
  const replies=await Promise.allSettled([cliInput(body,...advance,'-'),cli(...advance,body)]);
  assert.equal(replies.filter(r=>r.status==='fulfilled').length,1);
  assert.match(replies.find(r=>r.status==='rejected').reason.stderr,/批次/);
  const task=await next;
  assert.equal(task.wave,2);
  assert.equal(task.focus,'补充探索');
  assert.deepEqual(task.items,first.items);
  const late=await cli('give',id,'late','1','过期','旧文','--stay','--wave=1');
  assert.equal(late.wave,2);
  assert.deepEqual(late.items,first.items);
  assert.equal((await cli('wait',id,'1','2','--wave=1')).wave,2);
  const receipt=await cli('give',id,'a','1','丙','三','--wave=2');
  assert.equal(receipt.tag,'1-3');
  const sealed=host.checkpoint({...review,wave:2,seen:['1-1','1-2','1-3'],action:'finish'});
  assert.equal(sealed.phase,'sealed');
  assert.deepEqual(sealed.unfinished,['late']);
});

test('转向订阅跳过追加、封存和已有首稿的改口，只响应在制首稿前的换题',async t=>{
  const {host,fish,view}=fixture(t);
  const reserve=fish.take('reserve',{interrupt:true});
  host.post({round:0,input:'冷场'});
  await fish.take('a');
  host.checkpoint(review);
  await fish.take('a');
  assert.deepEqual(view.status().standby,['reserve']);
  host.checkpoint({...review,wave:2,action:'finish'});
  host.post({round:1,input:'新题'});
  assert.deepEqual(view.status().standby,['reserve']);
  await fish.take('a');
  const tag=fish.give({round:2,wave:1,author:'a',...works[0]}).tag;
  host.checkpoint({...review,round:2,seen:[tag],novel:[tag]});
  await fish.take('a');
  host.post({round:2,input:'改口',revise:true,refs:[tag]});
  assert.deepEqual(view.status().standby,['reserve']);
  await fish.take('a');
  host.post({round:3,input:'另起一题'});
  const task=await reserve;
  assert.equal(task.wave,1);
  assert.deepEqual(task.context,[{round:4,input:'另起一题',refs:[],source:'unspecified'}]);
  const subscribed=fish.give({round:4,wave:1,author:'reserve',...works[1],standby:true});
  host.checkpoint({...review,round:4,seen:['4-1'],novel:['4-1']});
  assert.deepEqual(view.status().standby,['reserve']);
  host.end();
  assert.equal((await subscribed).status,'ended');
});

test('并发改口优先于旧评审，抢占后整轮仅有新原话与指定原件',async t=>{
  const {id,host,fish,view}=fixture(t);
  host.post({round:0,input:'题面'});
  await fish.take('a');
  fish.give({round:1,wave:1,author:'a',...works[0]});
  host.checkpoint({...review,seen:['1-1'],novel:['1-1']});
  await fish.take('a');
  const body=JSON.stringify({seen:['1-1'],novel:[],action:'expand',reason:'继续'});
  const [revision,checkpoint]=await Promise.allSettled([
    cli('revise',id,'1','  最新原话\n','1-1','--user'),cli('checkpoint',id,'1','2',body)
  ]);
  assert.equal(revision.status,'fulfilled');
  if(checkpoint.status==='rejected')assert.match(checkpoint.reason.stderr,/轮次/);
  else assert.equal(checkpoint.value.wave,3);
  const task=await fish.take('a');
  assert.equal(task.round,2);
  assert.equal(task.wave,1);
  assert.deepEqual(task.context[1],{round:2,input:'  最新原话\n',refs:[{tag:'1-1',...works[0]}],source:'user'});
  assert.equal(fish.give({round:1,wave:2,author:'a',...works[1]}).status,'superseded');
  assert.throws(()=>host.checkpoint({...review,wave:2,seen:['1-1']}),/轮次/);
  assert.deepEqual(view.status().items,[]);
  assert.equal(view.status(1).phase,'sealed');
});

test('直交场次没有批次，不能通过评审切换模式',async t=>{
  const {id}=await cli('open');
  const {host,fish,view}=fixture(t,id);
  host.post({round:0,input:'直交'});
  assert.equal('wave' in await fish.take('a'),false);
  assert.throws(()=>host.checkpoint(review),/全景/);
  assert.throws(()=>fish.give({round:1,wave:1,author:'a',...works[0]}),/直交/);
  assert.equal(fish.give({round:1,author:'a',...works[0]}).tag,'1-1');
  assert.equal('waves' in view.status(),false);
});
