import {test} from 'node:test';
import assert from 'node:assert/strict';
import {execFile} from 'node:child_process';
import {promisify} from 'node:util';
import {fileURLToPath} from 'node:url';
import {createNativeSession,openNativeSession} from '../experiments/native-bus.mjs';
import {settings} from '../experiments/settings.mjs';

const cliWithInput=async(input,...args)=>{
  const result=promisify(execFile)(process.execPath,[
    fileURLToPath(new URL('../experiments/native.mjs',import.meta.url)),...args],{cwd:'/'});
  result.child.stdin.end(input);
  return JSON.parse((await result).stdout);
};
const cli=(...args)=>cliWithInput(undefined,...args);
function fixture(t){
  const id=createNativeSession();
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
