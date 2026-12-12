import {test} from 'node:test';
import assert from 'node:assert/strict';
import {execFile} from 'node:child_process';
import {readFileSync} from 'node:fs';
import {fileURLToPath} from 'node:url';
import {promisify} from 'node:util';
import {createNativeSession,openNativeSession} from '../experiments/native-bus.mjs';
import {buildPanorama} from '../experiments/panorama.mjs';

const cliPath=fileURLToPath(new URL('../experiments/native.mjs',import.meta.url));
async function cliInput(input,...args){
  const run=promisify(execFile)(process.execPath,[cliPath,...args],{cwd:'/',timeout:5000});
  run.child.stdin.end(input);
  return JSON.parse((await run).stdout);
}
const cli=(...args)=>cliInput(undefined,...args);
const input='  街角的店\n';
const works=[{title:'  甲\n',sample:'  店里\n'},{title:'乙',sample:'窗外'}];
function draft(round=1){
  const a=round+'-1',b=round+'-2';
  return {
    title:'  一扇窗 | 两侧\n',
    judgment:{text:'可能在意的是距离',refs:[b]},
    highlight:{text:'可以隔窗打招呼',refs:[a,b]},
    tension:{text:'窗要不要打开？',refs:[b,a]},
    directions:[
      {name:'店里',example:'推开窗',basis:'室内',refs:[a],relevance:0.4},
      {name:'街上',example:'隔窗挥手',basis:'室外',refs:[b],relevance:0.9}
    ]
  };
}
function fixture(t,panorama=true){
  const id=createNativeSession({panorama});
  const host=openNativeSession(id),view=openNativeSession(id,undefined,true);
  t.after(host.close);
  t.after(view.close);
  host.post({round:0,input,source:'user'});
  return {id,host,view};
}
const review={round:1,wave:1,action:'finish',reason:'已有对照',seen:['1-1','1-2'],novel:['1-1']};
async function seal(host,round=1){
  await host.take('a');
  const {tags}=host.giveMany({author:'a',round,wave:1,items:works});
  host.checkpoint({...review,round,seen:tags,novel:tags});
}

test('封存报告保留每批尝试、原件、推断出处和计时，回看不受调用方改写影响',async t=>{
  const {id,host,view}=fixture(t);
  await host.take('slow');
  await host.take('a');
  host.give({round:1,wave:1,author:'a',...works[0]});
  host.checkpoint({...review,action:'expand',seen:['1-1'],reason:'再看街上'});
  await host.take('other');
  await host.take('b');
  host.give({round:1,wave:2,author:'b',...works[1]});
  host.group({round:1,groups:[review.seen]});
  host.checkpoint({...review,wave:2,novel:['1-2']});
  const state=view.status(),body=draft();
  assert.equal(state.reportId,null);
  const published=host.publishReport({round:1,draft:body});
  const {reportId,publishedAt}=published;
  assert.ok(typeof reportId==='string'&&reportId.length);
  assert.ok(publishedAt>=state.waves.at(-1).endedAt);
  const expected={id,round:1,topic:1,input,source:'user',at:state.at,reportId,publishedAt,ms:publishedAt-state.at,
    items:state.items,semanticGroups:state.semanticGroups,waves:state.waves,...buildPanorama({...state,draft:body})};
  assert.deepEqual(expected.unfinished,['slow','other']);
  assert.deepEqual(published,{...expected,canDeliver:true});
  assert.deepEqual(view.status(),{...state,reportId});
  body.highlight.refs.pop();
  published.items[0].sample='篡改';
  published.waves.length=0;
  const history=view.getReport();
  assert.deepEqual(history,{...expected,canDeliver:false});
  history.judgment.text='篡改';
  assert.throws(()=>host.publishReport({round:1,draft:{...draft(),title:'替换'}}),/已发布/);
  assert.deepEqual(host.getReport(1),{...expected,canDeliver:false});
});

test('收集中、空轮、错误轮次和无效分组或引文均不能取得许可，失败后可补正',async t=>{
  const {host,view}=fixture(t);
  const publish=()=>host.publishReport({round:1,draft:draft()});
  assert.throws(publish,/封存/);
  host.checkpoint({...review,seen:[],novel:[]});
  assert.throws(publish,/原件/);
  assert.throws(()=>view.getReport(1));
  host.post({round:1,input:'再试',revise:true});
  await seal(host,2);
  const state=view.status(),body=draft(2);
  for(const round of [undefined,null,'2',1,2.1,3])assert.throws(()=>host.publishReport({round,draft:body}));
  const [one,two]=body.directions;
  for(const bad of [null,draft(),{...body,directions:[one]},{...body,directions:[one,two,one]},
    {...body,judgment:{text:'越界',refs:['1-1']}},{...body,reportId:'指定编号'}]){
    assert.throws(()=>host.publishReport({round:2,draft:bad}));
    assert.deepEqual(view.status(),state);
    assert.throws(()=>view.getReport());
  }
  assert.equal(host.publishReport({round:2,draft:body}).canDeliver,true);
  assert.deepEqual(view.getReport().coverage.tags,['2-1','2-2']);
});

test('并发发布只交付一次，CLI 支持标准输入，结束后只读回看各轮快照',async t=>{
  const {id,host,view}=fixture(t);
  await seal(host);
  const args=['publish',id,'1'];
  await assert.rejects(cli(...args,'{'));
  const results=await Promise.allSettled([
    cliInput(JSON.stringify(draft()),...args,'-'),cli(...args,JSON.stringify({...draft(),title:'另一份'}))
  ]);
  assert.equal(results.filter(r=>r.status==='fulfilled').length,1);
  assert.match(results.find(r=>r.status==='rejected').reason.stderr,/已发布/);
  const first=results.find(r=>r.status==='fulfilled').value;
  assert.equal(first.canDeliver,true);
  assert.equal(first.reportId,view.status().reportId);
  assert.deepEqual(await cli('report',id),{...first,canDeliver:false});
  host.post({round:1,revise:true,input:'改到夜里'});
  assert.equal(view.status().reportId,null);
  assert.throws(()=>view.getReport());
  await seal(host,2);
  const second=await cliInput(JSON.stringify(draft(2)),'publish',id,'2','-');
  assert.notEqual(second.reportId,first.reportId);
  host.end();
  const file=new URL('../tmp/native/'+id+'/native.db',import.meta.url);
  const before=readFileSync(file);
  assert.deepEqual(await cli('report',id,'1'),{...first,canDeliver:false});
  assert.deepEqual(await cli('report',id),{...second,canDeliver:false});
  assert.equal(view.status(1).reportId,first.reportId);
  assert.equal(view.status().round,2);
  for(const round of [0,-1,null,'1',3])assert.throws(()=>view.getReport(round));
  await assert.rejects(cli('report',id,'1','2'));
  assert.deepEqual(readFileSync(file),before);
});

test('显式关联的反馈与报告分开，所有后续作者收到相同原话和有序原件',async t=>{
  const {id,host,view}=fixture(t);
  await seal(host);
  const {reportId,title,markdown}=host.publishReport({round:1,draft:draft()});
  const flag='--report='+reportId,feedback='  保留街上\n再看店里  ';
  for(const args of [['post',id,'1','换题',flag],['revise',id,'1','重复',flag,flag],
    ['revise',id,'1','空引用','--report='],['revise',id,'1','  ',flag],
    ['revise',id,'1',flag],['revise',id,'1','--user',flag]]){
    await assert.rejects(cli(...args));
  }
  assert.equal(view.status().round,1);
  const refs=['1-2','1-1'];
  await cliInput(feedback,'revise',id,'1','-',refs[0],flag,refs[1],'--user');
  const context=[{round:1,input,source:'user',refs:[]},
    {round:2,input:feedback,source:'user',refs:[{tag:'1-2',...works[1]},{tag:'1-1',...works[0]}],
      reportId,report:{round:1,title,markdown}}];
  assert.deepEqual(view.status().refs,refs);
  assert.equal(view.status().feedbackReportId,reportId);
  assert.equal(view.status().reportId,null);
  assert.deepEqual((await host.take('a')).context,context);
  assert.deepEqual((await cli('take',id,'b')).context,context);
  host.checkpoint({...review,round:2,action:'expand',seen:[],novel:[]});
  assert.deepEqual((await host.take('late')).context,context);
  host.post({round:2,revise:true,input:'只谈报告',reportId,source:'proxy'});
  assert.deepEqual((await host.take('a')).context,[...context,
    {round:3,input:'只谈报告',source:'proxy',reportId,report:{round:1,title,markdown},refs:[]}]);
});

test('同号异场、跨题、跨报告和重复引用均被拒绝，仍可按原件跨轮改口',async t=>{
  const {host,view}=fixture(t);
  const other=fixture(t).host;
  await seal(host);
  await seal(other);
  const {reportId}=host.publishReport({round:1,draft:draft()});
  const foreign=other.publishReport({round:1,draft:draft()});
  host.post({round:1,input:'继续',revise:true});
  await seal(host,2);
  const state=view.status();
  const revision={round:2,input:'改口',revise:true,reportId,refs:['1-1']};
  for(const bad of [{reportId:foreign.reportId},{reportId:null},{reportId:123},{reportId:'未知'},
    {refs:['1-1','2-1']},{refs:['1-2','1-2']},{refs:['1-3']},{refs:'1-1'},{revise:false,refs:[]},{revise:'false'}]){
    assert.throws(()=>host.post({...revision,...bad}));
    assert.deepEqual(view.status(),state);
  }
  host.post({round:2,revise:true,input:'只看原件',refs:['2-2','1-1']});
  assert.deepEqual((await host.take('a')).context.at(-1),{round:3,input:'只看原件',source:'unspecified',
    refs:[{tag:'2-2',...works[1]},{tag:'1-1',...works[0]}]});
  host.post({round:3,input:'新题'});
  assert.throws(()=>host.post({...revision,round:4,refs:[]}),/跨题/);
  assert.deepEqual((await host.take('a')).context,[{round:4,input:'新题',source:'unspecified',refs:[]}]);
});

test('改口先到使旧报告和迟稿失效，场次结束不能补发',async t=>{
  const {host,view}=fixture(t);
  await host.take('slow');
  await seal(host);
  host.post({round:1,revise:true,input:'改口优先',refs:['1-1']});
  assert.throws(()=>host.publishReport({round:1,draft:draft()}),/轮次/);
  assert.equal(host.give({round:1,wave:1,author:'slow',...works[0]}).status,'superseded');
  assert.equal(view.status(1).reportId,null);
  assert.deepEqual(view.status().items,[]);
  await seal(host,2);
  host.end();
  assert.throws(()=>host.publishReport({round:2,draft:draft(2)}),/结束/);
  assert.throws(()=>view.getReport());
  assert.equal(view.status().reportId,null);
});

test('直交场次拒绝报告操作并保持原交付和反馈形态',async t=>{
  const {host,view}=fixture(t,false);
  await host.take('a');
  host.giveMany({round:1,author:'a',items:works});
  assert.throws(()=>host.publishReport({round:1,draft:draft()}),/全景/);
  assert.throws(()=>view.getReport(1),/全景/);
  assert.throws(()=>host.post({round:1,revise:true,input:'改口',reportId:'未知'}));
  assert.equal('reportId' in view.status(),false);
  host.post({round:1,revise:true,input:'保留',refs:['1-1']});
  assert.deepEqual((await host.take('a')).context.at(-1),
    {round:2,input:'保留',source:'unspecified',refs:[{tag:'1-1',...works[0]}]});
});
