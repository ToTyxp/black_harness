import test from 'node:test';
import assert from 'node:assert/strict';
import {execFile} from 'node:child_process';
import {readFileSync,readdirSync} from 'node:fs';
import {fileURLToPath} from 'node:url';
import {promisify} from 'node:util';
import {createNativeSession,openNativeSession} from '../experiments/native-bus.mjs';
import {buildPanorama} from '../experiments/panorama.mjs';
import {metrics} from '../benchmarks/panorama.mjs';

const cliPath=fileURLToPath(new URL('../experiments/native.mjs',import.meta.url));
async function cli(args,input){
  const run=promisify(execFile)(process.execPath,[cliPath,...args],{cwd:'/',timeout:5000});
  run.child.stdin.end(input);
  return JSON.parse((await run).stdout);
}
const works=[{title:'不计标题',sample:'A\t😀　B\uFEFF'},{title:'乙',sample:'𠮷\r\n🌊\u0085e\u0301'}];
function request(round=1){
  const a=round+'-1',b=round+'-2';
  return {round,draft:{
    title:'窗口 | 两侧',
    judgment:{text:'先看街上',refs:[b]},
    highlight:{text:'隔窗挥手',refs:[a,b]},
    tension:{text:'是否开窗？',refs:[a]},
    directions:[
      {name:'室内',example:'开窗|关窗\\回看',basis:'从屋内看',refs:[a],relevance:1},
      {name:'街上',example:'停下\n脚步',basis:'从街上看',refs:[b],relevance:0.5}
    ],
    media:{text:'🪟\n↔️',refs:[a]}
  }};
}
function fixture(t,panorama=true){
  const id=createNativeSession({panorama});
  const host=openNativeSession(id),view=openNativeSession(id,undefined,true);
  t.after(host.close);
  t.after(view.close);
  host.post({round:0,input:'窗边'});
  return {id,host,view};
}
async function seal(host,round=1,items=works,pins=[]){
  await host.take('a');
  const {tags}=host.giveMany({author:'a',round,wave:1,items});
  host.checkpoint({round,wave:1,action:'finish',reason:'已看两侧',seen:tags,novel:tags,pins});
}

test('只读预览计入表格转义、媒体和未完成提示，原件只计非空白正文码点',async t=>{
  const {host,view,id}=fixture(t);
  await host.take('slow');
  await seal(host,1,works,[{tag:'1-1',text:'开窗|关窗'}]);
  const state=view.status(),input=request();
  const dir=new URL('../tmp/native/'+id+'/',import.meta.url);
  const files=()=>readdirSync(dir).map(name=>[name,readFileSync(new URL(name,dir))]);
  const before=files();
  const {markdown}=buildPanorama({...state,...input});
  assert.ok(markdown.includes('开窗\\|关窗\\\\回看'));
  assert.ok(markdown.includes(input.draft.media.text));
  assert.match(markdown,/1 位作者未完成/);
  const panorama=markdown.match(/\S/gu).length;
  const preview=view.previewReport(input);
  const {previewId}=preview;
  assert.ok(typeof previewId==='string'&&previewId.length);
  assert.deepEqual(preview,{id,round:1,markdown,previewId,canDeliver:false,
    reading:{individual:7,panorama,compression:1-panorama/7,meetsTarget:false}});
  assert.deepEqual(host.previewReport(input),preview);
  assert.deepEqual(view.status(),state);
  assert.throws(()=>view.getReport(),/未发布/);
  assert.deepEqual(files(),before);
  const sent=host.publishReport({...input,previewId});
  assert.equal(sent.markdown,markdown);
  assert.equal(sent.canDeliver,true);
  assert.throws(()=>view.previewReport(input),/已发布/);
  assert.throws(()=>host.publishReport({...input,previewId}),/已发布/);
  assert.deepEqual(view.getReport(),{...sent,canDeliver:false});
});

test('压缩率与基准同口径，70% 上下一个码点不舍入',async t=>{
  const {host,view,id}=fixture(t);
  await seal(host,1,works.map(item=>({...item,sample:'𠮷 '.repeat(1500)})));
  const {items}=view.status();
  const input=request();
  const base=buildPanorama({items,...input}).markdown.match(/\S/gu).length;
  for(const panorama of [899,900,901]){
    const {draft}=request();
    draft.judgment.text+='字'.repeat(panorama-base);
    const {reading}=view.previewReport({round:1,draft});
    const {cases:[row]}=metrics([{id,items,draft,groups:[],critical:[]}]);
    assert.deepEqual(reading,{individual:3000,panorama,compression:1-panorama/3000,meetsTarget:panorama<=900});
    assert.deepEqual(row.reading,{individual:3000,deduplicated:3000,panorama,compression:reading.compression});
  }
});

test('原件全为 Unicode 空白时不返回无穷压缩率',async t=>{
  const {host,view}=fixture(t);
  await seal(host,1,works.map(item=>({...item,sample:'\u0085'})));
  assert.throws(()=>view.previewReport(request()),/非空白/);
  assert.equal(view.status().reportId,null);
});

test('同文换出处、归属或依据也使预览失效，等价投影仍可发布',async t=>{
  const {host,view}=fixture(t);
  await seal(host);
  const input=request(),{previewId,markdown}=view.previewReport(input);
  const state=view.status();
  for(const change of [
    d=>d.judgment.refs=['1-1'],
    d=>d.highlight.refs.reverse(),
    d=>d.media.refs=['1-2'],
    d=>d.directions[0].basis='另一理由',
    d=>[d.directions[0].refs,d.directions[1].refs]=[d.directions[1].refs,d.directions[0].refs]
  ]){
    const changed=request();
    change(changed.draft);
    const other=view.previewReport(changed);
    assert.equal(other.markdown,markdown);
    assert.notEqual(other.previewId,previewId);
    assert.throws(()=>host.publishReport({...changed,previewId}),/预览/);
  }
  for(const bad of ['',undefined,null,false,0,' ',[previewId],previewId+'x'])
    assert.throws(()=>host.publishReport({...input,previewId:bad}),/预览/);
  assert.throws(()=>host.publishReport({...input,draft:{...input.draft,previewId}}));
  assert.deepEqual(view.status(),state);
  assert.throws(()=>view.getReport(),/未发布/);
  input.draft.directions.reverse();
  input.draft.similarities=[];
  assert.equal(view.previewReport(input).previewId,previewId);
  assert.equal(host.publishReport({...input,previewId}).canDeliver,true);
});

test('全景轮次和场次隔离，过期、空轮、收集中、结束和直交都不能预览',async t=>{
  const {host,view}=fixture(t),other=fixture(t);
  const input=request();
  assert.throws(()=>fixture(t,false).view.previewReport(input),/全景/);
  assert.throws(()=>view.previewReport(input),/封存/);
  await seal(host);
  await seal(other.host);
  const {previewId}=view.previewReport(input);
  assert.notEqual(other.view.previewReport(input).previewId,previewId);
  assert.throws(()=>other.host.publishReport({...input,previewId}),/预览/);
  assert.equal(other.host.publishReport(input).canDeliver,true);
  host.post({round:1,input:'再看'});
  assert.throws(()=>view.previewReport(input),/轮次/);
  assert.throws(()=>host.publishReport({...input,previewId}),/轮次/);
  host.checkpoint({round:2,wave:1,reason:'没有稿件',action:'finish',seen:[],novel:[]});
  assert.throws(()=>view.previewReport(request(2)),/原件/);
  host.post({round:2,input:'重试'});
  await seal(host,3);
  assert.throws(()=>view.previewReport({...input,round:3}),/引用/);
  assert.throws(()=>host.publishReport({...request(3),previewId}),/预览/);
  host.end();
  assert.throws(()=>view.previewReport(request(3)),/结束/);
});

test('预览沿用覆盖与同源可见保护句校验，草稿不能替换封存数据',async t=>{
  const {host,view}=fixture(t);
  await seal(host,1,works,[{tag:'1-1',text:'开窗|关窗'}]);
  const {draft}=request();
  assert.throws(()=>view.previewReport({round:1,draft:{...draft,directions:draft.directions.slice(1)}}),/未覆盖/);
  for(const patch of [{pins:[]},{id:'异场'},{round:2},{previewId:'自填'}])
    assert.throws(()=>view.previewReport({round:1,draft:{...draft,...patch}}));
  draft.directions[0].example='<!--开窗|关窗-->';
  draft.directions[1].example='开窗|关窗';
  assert.throws(()=>view.previewReport({round:1,draft,pins:[]}),/1-1/);
  assert.equal(view.previewReport(request()).canDeliver,false);
});

test('CLI 核对标准输入和参数，错版不占许可，并发确认只有一次能交付',async t=>{
  const {host,id,view}=fixture(t);
  await seal(host);
  const {draft}=request(),json=JSON.stringify(draft);
  const preview=await cli(['preview',id,'1','-'],json);
  assert.deepEqual(preview,view.previewReport(request()));
  const flag='--preview='+preview.previewId;
  const publish=['publish',id,'1'];
  for(const tail of [[json,flag,flag],[flag,json],[json,'--preview'],[json,'--preview='],
    [json,'--preview','x'],[json,'--preview=wrong'],[json,'--other=x']])
    await assert.rejects(cli([...publish,...tail]));
  await assert.rejects(cli(['preview',id,'1',json,flag]));
  draft.judgment.text='先看屋内';
  const final=JSON.stringify(draft);
  await assert.rejects(cli([...publish,'-',flag],final),/预览/);
  assert.equal(view.status().reportId,null);
  const checked=await cli(['preview',id,'1',final]);
  const confirm='--preview='+checked.previewId;
  const results=await Promise.allSettled([cli([...publish,'-',confirm],final),cli([...publish,final,confirm])]);
  assert.equal(results.filter(r=>r.status==='fulfilled').length,1);
  assert.match(results.find(r=>r.status==='rejected').reason.stderr,/已发布/);
  const sent=results.find(r=>r.status==='fulfilled').value;
  assert.equal(sent.canDeliver,true);
  assert.equal(sent.markdown,checked.markdown);
  assert.deepEqual(await cli(['report',id]),{...sent,canDeliver:false});
  host.post({round:1,input:'再看'});
  await seal(host,2);
  assert.equal((await cli(['publish',id,'2',JSON.stringify(request(2).draft)])).canDeliver,true);
});
