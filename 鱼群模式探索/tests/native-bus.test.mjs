import {test} from 'node:test';
import assert from 'node:assert/strict';
import {execFile} from 'node:child_process';
import {randomBytes} from 'node:crypto';
import {mkdirSync,readFileSync} from 'node:fs';
import {DatabaseSync} from 'node:sqlite';
import {setTimeout as delay} from 'node:timers/promises';
import {promisify} from 'node:util';
import {fileURLToPath} from 'node:url';
import {createNativeSession,openNativeSession} from '../experiments/native-bus.mjs';
import {settings} from '../experiments/settings.mjs';

const cliWithInput=async(input,...args)=>{
  const result=promisify(execFile)(process.execPath,[
    fileURLToPath(new URL('../experiments/native.mjs',import.meta.url)),...args],{cwd:'/',timeout:5000});
  result.child.stdin.end(input);
  return JSON.parse((await result).stdout);
};
const cli=(...args)=>cliWithInput(undefined,...args);
function fixture(t,id=createNativeSession()){
  const policy={...settings,nativePollMs:5,nativeFirstMs:200,nativeStandbyMs:300};
  const open=(readOnly=false)=>{
    const api=openNativeSession(id,policy,readOnly);
    t.after(api.close);
    return api;
  };
  return {id,host:open(),watcher:open(true),fish:open()};
}
test('一条广播让独立候场者收到原话，第一份就可以取走',async t=>{
  const {id,host,watcher,fish}=fixture(t);
  const a=fish.take('a'),b=fish.take('b');
  assert.deepEqual(watcher.status().available,['a','b']);
  host.post({round:0,input:'我想让项目经验留到第二天',source:'proxy'});
  const [one,two]=await Promise.all([a,b]);
  assert.equal(one.round,1);
  assert.equal(one.context[0].source,'proxy');
  assert.deepEqual(two.context,one.context);
  const incoming=watcher.wait(1);
  fish.give({round:1,author:'a',title:'隔夜继续',sample:'昨天写下猜测。今天从入口重放。'});
  const first=await incoming;
  assert.equal(first.items.length,1);
  assert.equal(first.items[0].tag,'1-1');
  assert.equal(first.id,id);
  assert.throws(()=>fish.give({round:1,author:'a',title:'重复',sample:'重复'}),/已经交稿/);
  fish.give({round:1,author:'b',title:'另一标题',sample:first.items[0].sample});
  assert.deepEqual(watcher.status().items.map(i=>i.group),['1-1','1-1']);
  assert.throws(()=>watcher.end());
});
test('声明只提供同轮方向与交稿标题，不声明也能直接交稿，编号与同文归组不变',async t=>{
  const {id,host,fish,watcher}=fixture(t);
  host.post({round:0,input:'街角'});
  assert.deepEqual((await fish.take('a')).declarations,[]);
  await fish.take('b');
  const text='  从窗内看街道\n';
  const first=await cliWithInput(text,'declare',id,'a','1','-');
  assert.deepEqual(first.declarations,[]);
  assert.deepEqual(first.neighbors,[]);
  const prior=[{author:'a',text}];
  assert.deepEqual((await cli('take',id,'c')).declarations,prior);
  const give=author=>fish.give({round:1,author,title:'标题'+author,sample:'同文'});
  assert.equal(give('c').tag,'1-1');
  assert.throws(()=>fish.declare({round:1,author:'c',text:'补报'}),/已经交稿/);
  assert.equal(give('a').tag,'1-2');
  const second=fish.declare({round:1,author:'b',text:'从街上看橱窗'});
  assert.deepEqual(second.declarations,prior);
  assert.deepEqual(second.neighbors,[{tag:'1-1',title:'标题c'},{tag:'1-2',title:'标题a'}]);
  assert.equal(give('b').tag,'1-3');
  assert.deepEqual(watcher.status().items.map(i=>i.group),['1-1','1-1','1-1']);
});
test('并发声明各自看到事务顺序中排在自己之前的全部方向',async t=>{
  const {id,host,fish,watcher}=fixture(t);
  host.post({round:0,input:'时间'});
  const names=['red','tan','blue'];
  for(const name of names)await fish.take(name);
  const replies=await Promise.all(names.map(n=>cli('declare',id,n,'1','方向'+n)));
  const {declarations}=watcher.status();
  assert.equal(declarations.length,names.length);
  for(const [i,author] of names.entries()){
    const pos=declarations.findIndex(d=>d.author===author);
    assert.deepEqual(declarations[pos],{author,text:'方向'+author});
    assert.deepEqual(replies[i].declarations,declarations.slice(0,pos));
  }
});
test('未接题、无效内容和重复声明均不写入，改口隔离方向并保留原稿引用',async t=>{
  const {id,host,fish,watcher}=fixture(t);
  host.post({round:0,input:'白天'});
  const declare=(round,text)=>fish.declare({round,author:'a',text});
  assert.throws(()=>declare(1,'未接题'),/未领取/);
  await fish.take('a');
  for(const text of [undefined,1,'  \n','字'.repeat(settings.maxInput+1)])
    assert.throws(()=>declare(1,text),/为空或过长/);
  await assert.rejects(cli('declare',id,'a','1','内容','多余参数'));
  assert.throws(()=>declare(2,'未来'),/轮次/);
  assert.deepEqual(watcher.status().declarations,[]);
  declare(1,'光线');
  assert.throws(()=>declare(1,'替换'),/已经声明/);
  await fish.take('b');
  fish.give({round:1,author:'b',title:'街景',sample:'原稿'});
  host.post({round:1,revise:true,input:'夜晚',refs:['1-1']});
  assert.throws(()=>declare(1,'迟到'),/轮次/);
  assert.throws(()=>declare(2,'未重新接题'),/未领取/);
  const next=await fish.take('a');
  assert.deepEqual(next.declarations,[]);
  assert.deepEqual(next.neighbors,[]);
  assert.equal(next.context[1].refs[0].sample,'原稿');
  assert.deepEqual(declare(2,'声音').declarations,[]);
  await fish.take('b');
  host.end();
  assert.throws(()=>fish.declare({round:2,author:'b',text:'结束后'}),/已结束/);
  assert.deepEqual(watcher.status().declarations,[{author:'a',text:'声音'}]);
  assert.deepEqual((await cli('status',id,'1')).declarations,[{author:'a',text:'光线'}]);
});
async function deliver(fish,round,samples){
  for(const [i,sample] of samples.entries()){
    const author='fish'+i;
    await fish.take(author);
    fish.give({round,author,title:'标题'+i,sample});
  }
}
test('反序语义组按到达顺序与同文传递合并，晚到稿件沿用分组，替换和撤销保留同文',async t=>{
  const {id,host,fish,watcher}=fixture(t);
  host.post({round:0,input:'街景'});
  await deliver(fish,1,['甲','乙','乙','丙\r\n','丙\n','丁','戊','己','庚','辛']);
  const original=watcher.status().items;
  const groups=[['1-10','1-9'],['1-6','1-5'],['1-4','1-3'],['1-2','1-1']];
  const receipt=await cliWithInput(JSON.stringify(groups)+'\n','group',id,'1','-');
  assert.deepEqual(receipt,{id,round:1,semanticGroups:groups});
  const state=await cli('wait',id,'1');
  assert.deepEqual(state.semanticGroups,groups);
  const expected=['1-1','1-1','1-1','1-1','1-1','1-1','1-7','1-8','1-9','1-9'];
  assert.deepEqual(state.items,original.map((item,i)=>({...item,group:expected[i]})));
  const pending=watcher.wait(1,10);
  await fish.take('late');
  fish.give({round:1,author:'late',title:'末稿',sample:'丁'});
  const late=await pending;
  assert.deepEqual(late.semanticGroups,groups);
  assert.deepEqual(late.items.map(i=>i.group),[...expected,'1-1']);
  const replacement=[['1-8','1-7']];
  await cli('group',id,'1',JSON.stringify(replacement));
  const replaced=watcher.status();
  assert.deepEqual(replaced.semanticGroups,replacement);
  assert.deepEqual(replaced.items.map(i=>i.group),
    ['1-1','1-2','1-2','1-4','1-4','1-6','1-7','1-7','1-9','1-10','1-6']);
  host.group({round:1,groups:[]});
  const cleared=watcher.status();
  assert.deepEqual(cleared.semanticGroups,[]);
  assert.deepEqual(cleared.items.slice(0,10),original);
  assert.equal(cleared.items[10].group,'1-6');
});
test('分组拒绝无效轮次、结构、未知或重复编号，整批失败不改变原分组',async t=>{
  const {id,host,fish,watcher}=fixture(t);
  assert.throws(()=>host.group({round:0,groups:[]}),/轮次/);
  host.post({round:0,input:'纸上'});
  await deliver(fish,1,['甲','乙','丙','丁']);
  const group=groups=>host.group({round:1,groups});
  group([['1-1','1-3']]);
  const before=watcher.status();
  for(const groups of [undefined,null,{},'[]',['1-1','1-2'],[[]],[['1-1']],
    [['1-1','1-1']],[['1-1',2]],[['1-1',['1-2']]],[['1-1','1-5']],
    [['1-1','1-2'],['1-3','1-2']],[['1-1','1-2'],['1-3','2-1']]]){
    assert.throws(()=>group(groups));
    assert.deepEqual(watcher.status(),before);
  }
  assert.throws(()=>host.group({round:2,groups:[]}),/轮次/);
  await assert.rejects(cli('group',id,'1','['));
  await assert.rejects(cli('group',id,'1'));
  await assert.rejects(cli('group',id,'1','[]','多余'));
  assert.deepEqual(watcher.status(),before);
});
test('改口隔离语义组，按原编号逐件引用，结束后只读回看每轮分组',async t=>{
  const {id,host,fish,watcher}=fixture(t);
  host.post({round:0,input:'原题'});
  await deliver(fish,1,['甲','乙','丙']);
  const groups=[['1-3','1-1','1-2']];
  host.group({round:1,groups});
  const first=watcher.status();
  assert.deepEqual(first.items.map(i=>i.group),['1-1','1-1','1-1']);
  host.post({round:1,revise:true,input:'再试',refs:groups[0]});
  assert.deepEqual(watcher.status().semanticGroups,[]);
  const next=await fish.take('reader');
  assert.deepEqual(next.context[1].refs,[
    {tag:'1-3',title:'标题2',sample:'丙'},
    {tag:'1-1',title:'标题0',sample:'甲'},
    {tag:'1-2',title:'标题1',sample:'乙'}
  ]);
  await deliver(fish,2,['甲','乙']);
  assert.throws(()=>host.group({round:1,groups:[]}),/轮次/);
  assert.throws(()=>host.group({round:2,groups:[['2-1','1-2']]}));
  const second=[['2-1','2-2']];
  host.group({round:2,groups:second});
  host.end();
  assert.throws(()=>host.group({round:2,groups:[]}),/已结束/);
  const history=await cli('status',id,'1');
  assert.deepEqual(history.semanticGroups,groups);
  assert.deepEqual(history.items,first.items);
  assert.deepEqual(watcher.status().semanticGroups,second);
});
test('同一题按引用顺序取原件，换题不泄漏上次背景',async t=>{
  const {host,fish}=fixture(t);
  host.post({round:0,input:'读缓存'});
  for(const author of ['a','b']){
    await fish.take(author);
    fish.give({round:1,author,title:author,sample:author+' 内容'});
  }
  host.post({round:1,revise:true,refs:['1-2','1-1'],input:'合在一起'});
  const second=await fish.take('a');
  assert.deepEqual(second.context[1].refs.map(i=>i.sample),['b 内容','a 内容']);
  host.post({round:2,revise:true,input:'不要额外面板'});
  const third=await fish.take('b');
  assert.equal(third.context.length,3);
  assert.equal(third.context[1].refs[0].sample,'b 内容');
  assert.throws(()=>host.post({round:3,revise:true,refs:['1-2','1-2'],input:'重复'}));
  host.post({round:3,input:'另一项工作'});
  assert.throws(()=>host.post({round:4,revise:true,refs:['1-1'],input:'跨题引用'}));
  const current=await fish.take('a');
  assert.equal(current.context.length,1);
  assert.equal(current.context[0].input,'另一项工作');
  assert.deepEqual(current.neighbors,[]);
});
test('改口先到，旧稿不能占编号；没有声明表和分组表的已结束场次仍可只读回看',async t=>{
  const {id,host,fish,watcher}=fixture(t);
  host.post({round:0,input:'旧'});
  await fish.take('a');
  host.post({round:1,input:'新',revise:true});
  const give=round=>fish.give({round,author:'a',title:'结果',sample:'完整样稿'});
  assert.equal(give(1).status,'superseded');
  assert.equal((await fish.take('a')).round,2);
  assert.equal(give(2).tag,'2-1');
  await deliver(fish,2,['完整样稿']);
  assert.equal(watcher.status(1).items.length,0);
  assert.throws(()=>host.post({round:1,input:'迟到'}));
  const waiting=fish.take('a');
  host.end();
  assert.equal((await waiting).status,'ended');
  const history=await cli('status',id);
  assert.deepEqual(history.declarations,[]);
  assert.deepEqual(history.semanticGroups,[]);
  assert.deepEqual(history.items.map(i=>[i.tag,i.group]),[['2-1','2-1'],['2-2','2-1']]);
  assert.throws(()=>host.post({round:2,input:'不再派发'}));
});
test('同一轮并发改口只有一次能生效，三进程交稿顺序稳定',async t=>{
  const {host,id,watcher}=fixture(t);
  const names=['red','tan','blue'];
  host.post({round:0,input:'页面切换'});
  const tasks=await Promise.all(names.map(n=>cli('take',id,n)));
  assert.ok(tasks.every(x=>x.round===1));
  await Promise.all(names.map(n=>cli('give',id,n,'1',n,'稿件'+n)));
  assert.deepEqual(watcher.status().items.map(i=>i.tag),['1-1','1-2','1-3']);
  const replies=await Promise.allSettled(names.map(n=>cli('revise',id,'1','换成'+n,'1-2','--proxy')));
  assert.equal(replies.filter(s=>s.status==='fulfilled').length,1);
  assert.equal(watcher.status().round,2);
  assert.deepEqual((await cli('status',id,'1')).items,watcher.status(1).items);
  assert.throws(()=>openNativeSession('../../other'));
});
test('give --stay 交完稿即可接新一轮；超时明确空闲',async t=>{
  const {host,id,fish}=fixture(t);
  host.post({round:0,input:'小题'});
  await fish.take('a');
  const next=cli('give',id,'a','1','测试','不执行程序','--stay');
  const result=await cli('wait',id,'1');
  assert.equal(result.items[0].sample,'不执行程序');
  host.post({round:1,input:'新题'});
  assert.equal((await next).round,2);
  fish.give({round:2,author:'a',title:'下一稿',sample:'检查'});
  assert.equal((await fish.take('a')).status,'idle');
  assert.equal(host.status().available.length,0);
});
test('转向订阅跳过首轮、空轮和已有首稿的反馈，改口时与普通作者拿到相同原件',async t=>{
  const {host,fish,watcher}=fixture(t);
  const pending=fish.take('reserve',{interrupt:true});
  const normal=fish.take('writer');
  assert.deepEqual(watcher.status().standby,['reserve']);
  assert.deepEqual(watcher.status().available,['writer']);
  await assert.rejects(host.take('writer',{interrupt:true}),/候场/);
  await assert.rejects(host.take('reserve'),/候场/);
  await assert.rejects(host.take('reserve',{interrupt:true}),/候场/);
  host.post({round:0,input:'无人来得及领取'});
  host.post({round:1,input:'  街角\n',source:'user'});
  assert.equal((await normal).round,2);
  assert.deepEqual(watcher.status().standby,['reserve']);
  await fish.take('slow');
  const items=[{title:'甲',sample:'一'},{title:'乙',sample:'二'}];
  fish.giveMany({round:2,author:'writer',items});
  const again=fish.take('writer');
  host.post({round:2,input:'保留两份',revise:true,refs:['2-2','2-1']});
  assert.equal((await again).round,3);
  assert.deepEqual(watcher.status().standby,['reserve']);
  await assert.rejects(host.take('reserve'),/候场/);
  host.post({round:3,input:'只画图',source:'user',revise:true});
  const regular=await fish.take('writer');
  const task=await pending;
  assert.equal(task.round,4);
  assert.deepEqual(task.context,regular.context);
  assert.deepEqual(task.context.map(x=>x.input),['  街角\n','保留两份','只画图']);
  assert.deepEqual(task.context[1].refs,[{tag:'2-2',...items[1]},{tag:'2-1',...items[0]}]);
  assert.deepEqual(watcher.status().standby,[]);
  await assert.rejects(host.take('reserve'),/重复领取/);
  await assert.rejects(host.take('reserve',{interrupt:true}),/重复领取/);
  fish.declare({author:'reserve',round:4,text:'街景'});
  assert.equal(fish.give({author:'reserve',round:4,...items[0]}).tag,'4-1');
});
test('登记不回领，未领取的转向随新轮失效，换题只交付新背景',async t=>{
  const {id,host,fish,watcher}=fixture(t);
  host.post({round:0,input:'旧题'});
  await fish.take('a');
  host.post({round:1,input:'已发生的转向',revise:true});
  const pending=fish.take('b',{interrupt:true});
  assert.deepEqual(watcher.status().standby,['b']);
  await fish.take('a');
  host.post({round:2,input:'来不及领取',revise:true});
  await assert.rejects(host.take('b'),/候场/);
  host.post({round:3,input:'上一轮无人领取'});
  assert.deepEqual(watcher.status().standby,['b']);
  await fish.take('a');
  host.post({round:4,input:'新题',source:'user'});
  const task=await pending;
  assert.deepEqual(task.context,[{round:5,input:'新题',refs:[],source:'user'}]);
  host.post({round:5,input:'再换题'});
  const late={author:'b',round:5,title:'迟到',sample:'旧稿',standby:true};
  assert.deepEqual(await fish.give(late),{id,round:5,status:'superseded'});
  assert.deepEqual(watcher.status(5).items,[]);
  assert.deepEqual(watcher.status().standby,[]);
});
test('转向候场限时，过期可重新登记，结束清空两类候场',async t=>{
  const {id,host,fish,watcher}=fixture(t);
  const listen=()=>fish.take('a',{interrupt:true});
  const idle=listen();
  host.post({round:0,input:'只有首轮'});
  assert.deepEqual(await idle,{id,status:'idle'});
  assert.deepEqual(watcher.status().standby,[]);
  const pending=listen();
  await fish.take('b');
  fish.give({round:1,author:'b',title:'甲',sample:'一'});
  const normal=fish.take('b');
  assert.deepEqual(watcher.status().standby,['a']);
  assert.deepEqual(watcher.status().available,['b']);
  host.end();
  assert.deepEqual(watcher.status().standby,[]);
  assert.deepEqual(watcher.status().available,[]);
  assert.deepEqual(await normal,{id,status:'ended'});
  assert.deepEqual(await pending,{id,status:'ended'});
  assert.deepEqual(await listen(),{id,status:'ended'});
});
test('CLI 只听转向，单稿和整包入库时同步归位，继续响应下一次中途改口',async t=>{
  const {id,host,fish,watcher}=fixture(t);
  let pending=cli('take',id,'b','--interrupt');
  const until=Date.now()+1500;
  while(!watcher.status().standby.length&&Date.now()<until)await delay(5);
  assert.deepEqual(watcher.status().standby,['b']);
  host.post({round:0,input:'开题'});
  const items=[{title:'甲',sample:'一'},{title:'乙',sample:'二'}];
  for(const round of [1,3,5]){
    await fish.take('a');
    host.post({round,input:'中途转向',revise:true});
    assert.equal((await pending).round,round+1);
    if(round===5)break;
    const n=String(round+1);
    pending=round===1?cli('give',id,'b',n,'甲','一','--standby'):
      cliWithInput(JSON.stringify(items),'give-many',id,'b',n,'-','--standby');
    const state=await watcher.wait(round+1);
    assert.deepEqual(state.standby,['b']);
    assert.deepEqual(state.available,[]);
    assert.deepEqual(state.items.map(i=>i.sample),round===1?['一']:['一','二']);
    host.post({round:round+1,input:'正常反馈',revise:true});
  }
});
test('拒绝重复、混用和错位的候场参数，保留领取与交稿资格',async t=>{
  const {id,host,fish,watcher}=fixture(t);
  host.post({round:0,input:'原题'});
  await assert.rejects(cli('take',id,'--interrupt'));
  await assert.rejects(cli('take',id,'a','--standby'));
  await assert.rejects(cli('take',id,'a','--interrupt','--interrupt'));
  await assert.rejects(fish.take('a',{interrupt:1}));
  await fish.take('a');
  const item={title:'甲',sample:'一'};
  for(const args of [['give',id,'a','1','甲','一'],['give-many',id,'a','1',JSON.stringify([item])]]){
    await assert.rejects(cli(...args,'--stay','--standby'));
    await assert.rejects(cli(...args,'--standby','--standby'));
    await assert.rejects(cli(...args,'--interrupt'));
  }
  assert.throws(()=>fish.give({author:'a',round:1,...item,standby:'yes'}));
  assert.deepEqual(watcher.status().items,[]);
  assert.deepEqual(watcher.status().standby,[]);
  const pending=fish.giveMany({author:'a',round:1,items:[item],standby:true});
  assert.deepEqual(watcher.status().standby,['a']);
  host.end();
  assert.equal((await pending).status,'ended');
});
test('保留代码首行缩进和用户原文，拒绝无效命令且不产生记录',async t=>{
  const {host,id,fish,watcher}=fixture(t);
  const input='  比较两个实现\n', sample='    if stale:\n        return\n';
  host.post({round:0,input,source:'proxy'});
  assert.equal((await fish.take('a')).context[0].input,input);
  await assert.rejects(cli('give',id,'a','1','测试',sample,'--wrong'));
  await assert.rejects(cli('revise',id,'1','多写一次','--user','--user'));
  assert.throws(()=>fish.give({round:2,author:'a',title:'测试',sample}));
  assert.throws(()=>fish.give({round:1,author:'a',title:'空',sample:'  '}));
  await assert.rejects(watcher.wait(1,-1));
  assert.equal(watcher.status().items.length,0);
  fish.give({round:1,author:'a',title:'测试',sample});
  assert.equal(watcher.status().items[0].sample,sample);
  assert.equal(watcher.status().input,input);
  assert.equal(watcher.status().source,'proxy');
});
test('整包逐件编号、声明可见标题，同文和语义归组均保留原稿，改口只带第二件',async t=>{
  const {id,host,fish,watcher}=fixture(t);
  host.post({round:0,input:'原题'});
  await fish.take('a');
  fish.declare({round:1,author:'a',text:'方向'});
  const items=[
    {title:'甲',sample:'同文\r\n'},{title:'  乙 ',sample:'  if (x) {\n    return;\n  }\n'},
    {title:'丙',sample:'同文\n'},{title:'丁',sample:'另稿'}
  ];
  const pending=watcher.wait(1,2);
  const receipt=fish.giveMany({round:1,author:'a',items});
  const first=await pending;
  const tags=['1-1','1-2','1-3','1-4'];
  assert.deepEqual(receipt,{id,round:1,tags,ms:first.items[0].ms,status:'delivered'});
  assert.deepEqual(first.items.map(({tag,author,title,sample,ms})=>({tag,author,title,sample,ms})),
    items.map((item,i)=>({...item,tag:tags[i],author:'a',ms:receipt.ms})));
  assert.deepEqual(first.items.map(i=>i.group),['1-1','1-2','1-1','1-4']);
  assert.deepEqual((await fish.take('b')).declarations,[{author:'a',text:'方向'}]);
  const declared=fish.declare({round:1,author:'b',text:'另一方向'});
  assert.deepEqual(declared.neighbors,items.map(({title},i)=>({tag:tags[i],title})));
  host.group({round:1,groups:[['1-3','1-2']]});
  const grouped=watcher.status();
  assert.deepEqual(grouped.items.map(i=>i.group),['1-1','1-1','1-1','1-4']);
  const waiting=fish.take('a');
  host.post({round:1,input:'改第二件',revise:true,refs:['1-2']});
  const next=await waiting;
  assert.deepEqual(next.context[1].refs,[{tag:'1-2',...items[1]}]);
  assert.deepEqual(next.neighbors,[]);
  assert.deepEqual(fish.giveMany({round:1,author:'b',items}),{id,round:1,status:'superseded'});
  assert.deepEqual(fish.giveMany({round:2,author:'a',items:[items[1]]}).tags,['2-1']);
  await fish.take('b');
  host.end();
  assert.deepEqual(fish.giveMany({round:2,author:'b',items}),{id,round:2,status:'superseded'});
  assert.deepEqual((await cli('status',id,'1')).items,grouped.items);
  assert.equal(watcher.status().items.length,1);
});
test('无效包不占号或消耗领取，单稿正文即使是稿件数组也原样保留',async t=>{
  const {id,host,fish,watcher}=fixture(t);
  host.post({round:0,input:'原题'});
  const one={title:'甲',sample:'原稿'};
  const submit=items=>fish.giveMany({round:1,author:'a',items});
  assert.throws(()=>submit([one]),/未领取/);
  await fish.take('a');
  for(const items of [undefined,null,one,[],[one,null],[one,{}],[one,,one],
    [one,{...one,title:' '}],[one,{...one,sample:42}],
    [one,{...one,title:'字'.repeat(settings.maxInput+1)}],
    [one,{...one,sample:'字'.repeat(settings.nativeSampleLimit+1)}]]){
    assert.throws(()=>submit(items));
  }
  const json=JSON.stringify([one,one]);
  await assert.rejects(cli('give-many',id,'a','1','['));
  await assert.rejects(cli('give-many',id,'a','1',json,'--wrong'));
  await assert.rejects(cli('give-many',id,'a','1',json,'--stay','--stay'));
  assert.deepEqual(watcher.status().items,[]);
  assert.deepEqual(submit([one,one]).tags,['1-1','1-2']);
  assert.throws(()=>submit([one]),/已经交稿/);
  assert.throws(()=>fish.give({round:1,author:'a',...one}),/已经交稿/);
  await fish.take('b');
  const receipt=await cli('give',id,'b','1','JSON',json);
  const last=watcher.status().items.at(-1);
  assert.deepEqual(receipt,{id,round:1,tag:'1-3',ms:last.ms,status:'delivered'});
  assert.equal(last.sample,json);
  assert.throws(()=>fish.giveMany({round:1,author:'b',items:[one]}),/已经交稿/);
});
test('多进程混交单稿和多稿，每包连续且同一领取只有一次成功',async t=>{
  const {id,host,fish,watcher}=fixture(t);
  host.post({round:0,input:'原题'});
  for(const author of ['red','blue','green','tan'])await fish.take(author);
  const packets=[['red',3],['blue',2],['green',1],['tan',1],['tan',2]].map(([author,n])=>({
    author,items:Array.from({length:n},(_,i)=>({title:author+i,sample:author+n+'-'+i}))
  }));
  const replies=await Promise.allSettled(packets.map(({author,items})=>items.length===1?
    cli('give',id,author,'1',items[0].title,items[0].sample):
    cli('give-many',id,author,'1',JSON.stringify(items))));
  const {items}=watcher.status();
  assert.equal(replies.filter(r=>r.status==='fulfilled').length,4);
  assert.deepEqual(items.map(i=>i.tag),items.map((_,i)=>'1-'+(i+1)));
  for(const [i,{author,items:packet}] of packets.entries()){
    const reply=replies[i];
    if(reply.status==='rejected'){
      assert.equal(author,'tan');
      assert.match(reply.reason.stderr,/已经交稿/);
      continue;
    }
    const rows=items.filter(item=>item.author===author);
    const offset=items.indexOf(rows[0]);
    assert.deepEqual(rows,items.slice(offset,offset+packet.length));
    assert.deepEqual(rows.map(({author,title,sample})=>({author,title,sample})),
      packet.map(item=>({author,...item})));
    assert.deepEqual(reply.value.tags??[reply.value.tag],rows.map(item=>item.tag));
  }
});
test('give-many --stay 在整包交付后领取下一轮',async t=>{
  const {id,host,fish}=fixture(t);
  host.post({round:0,input:'原题'});
  await fish.take('a');
  const items=[{title:'甲',sample:'一'},{title:'乙',sample:'二'}];
  const next=cliWithInput(JSON.stringify(items),'give-many',id,'a','1','-','--stay');
  const state=await cli('wait',id,'1','1');
  host.post({round:1,input:'再试',revise:true,refs:['1-2']});
  assert.equal(state.items.length,2);
  assert.deepEqual((await next).context[1].refs,[{tag:'1-2',...items[1]}]);
});
test('旧库拒绝多稿后仍可单稿续交，归档只读回看不改库',async t=>{
  const id=randomBytes(6).toString('hex');
  const dir=new URL('../tmp/native/'+id+'/',import.meta.url);
  mkdirSync(dir,{recursive:true,mode:0o700});
  const file=new URL('native.db',dir);
  const db=new DatabaseSync(fileURLToPath(file));
  try{
    db.exec(`
      CREATE TABLE turns (round INTEGER PRIMARY KEY, topic INTEGER, at INTEGER, input TEXT, refs TEXT, source TEXT);
      CREATE TABLE workers (name TEXT PRIMARY KEY, phase TEXT, last INTEGER, at INTEGER);
      CREATE TABLE items (round INTEGER, tag TEXT PRIMARY KEY, author TEXT, at INTEGER, title TEXT,
        sample TEXT, signature TEXT, UNIQUE(round,author));
      CREATE TABLE closed (at INTEGER);
      INSERT INTO turns VALUES(1,1,1,'原题','[]','user');
      INSERT INTO items VALUES(1,'1-1','a',2,'旧稿','  旧文  ','old');
      INSERT INTO workers VALUES('b','working',1,3);
    `);
  }finally{db.close()}
  const {host,watcher}=fixture(t,id);
  const before=watcher.status();
  assert.equal(before.items[0].sample,'  旧文  ');
  const items=[{title:'甲',sample:'一'},{title:'乙',sample:'二'}];
  await assert.rejects(cli('give-many',id,'b','1',JSON.stringify(items)),/旧场次.*单稿/);
  assert.deepEqual(watcher.status(),before);
  assert.equal((await cli('give',id,'b','1','续稿','新文')).tag,'1-2');
  host.end();
  const archived=readFileSync(file);
  const history=await cli('status',id,'1');
  assert.equal(history.ended,true);
  assert.deepEqual(history.standby,[]);
  assert.deepEqual(history.items[0],before.items[0]);
  assert.equal(history.items[1].sample,'新文');
  assert.deepEqual(readFileSync(file),archived);
});
