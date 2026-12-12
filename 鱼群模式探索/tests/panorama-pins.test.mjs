import test from 'node:test';
import assert from 'node:assert/strict';
import {spawnSync} from 'node:child_process';
import {fileURLToPath} from 'node:url';
import {metrics} from '../benchmarks/panorama.mjs';
import {createNativeSession,openNativeSession} from '../experiments/native-bus.mjs';
import {buildPanorama} from '../experiments/panorama.mjs';

const pins=[{tag:'1-1',text:'只改日期'},{tag:'1-2',text:'款项|条件\\均锁定'}];
const items=pins.map(({tag,text})=>({tag,title:'变更',sample:'用户要求'+text+'。'}));
function draft(){
  return {
    title:'变更复核',
    judgment:{text:'可能担心越权。',refs:['1-1']},
    highlight:{text:'可以锁定。',refs:['1-2']},
    tension:{text:'由谁确认？',refs:['1-1','1-2']},
    directions:[
      {name:'改动',example:'确认后只改日期。',basis:'操作',refs:['1-1'],relevance:0.4},
      {name:'锁定',example:pins[1].text,basis:'权限',refs:['1-2'],relevance:0.9}
    ]
  };
}
const review={round:1,wave:1,seen:['1-1','1-2'],novel:['1-1'],action:'finish',reason:'差异明确'};
async function fixture(t){
  const id=createNativeSession({panorama:true});
  const host=openNativeSession(id),view=openNativeSession(id,undefined,true);
  t.after(host.close);
  t.after(view.close);
  host.post({round:0,input:'改一下',source:'user'});
  await host.take('a');
  host.giveMany({author:'a',round:1,wave:1,items});
  return {id,host,view};
}

// [只改日期][b] 在 b 未定义时是字面文本，定义后是链接文字。
// 用同位置的图片区分两种解析，只有真实定义才会把文字变成 alt。
function checkDefinition(host,view,state,body,defined){
  const {text}=body.media;
  assert.equal(view.previewReport({round:1,draft:body}).canDeliver,false,text);
  const image={...body,judgment:{...body.judgment,text:'![只改日期][b]'}};
  if(!defined){
    assert.equal(view.previewReport({round:1,draft:image}).canDeliver,false,text);
    image.judgment.text='[b]: 图.svg\n\n'+image.judgment.text;
  }
  assert.throws(()=>view.previewReport({round:1,draft:image}),/1-1$/,text);
  assert.throws(()=>host.publishReport({round:1,draft:image}),/1-1$/,text);
  assert.deepEqual(view.status(),state);
  assert.throws(()=>view.getReport(),/未发布/);
}

test('补探可以追加早批原件的保护句，禁止重复或覆盖，改口另起清单',async t=>{
  const {host,view}=await fixture(t);
  host.checkpoint({...review,action:'expand',pins:[pins[1]]});
  const task=await host.take('a');
  assert.deepEqual(task.context,[{round:1,input:'改一下',source:'user',refs:[]}]);
  const {tag}=host.give({author:'a',round:1,wave:2,title:'确认',sample:'由用户确认'});
  const next={...review,wave:2,seen:[...review.seen,tag],novel:[tag]};
  const before=view.status();
  assert.deepEqual(before.pins,[pins[1]]);
  for(const bad of [[pins[1]],[pins[0],{...pins[1],text:'覆盖'}]]){
    assert.throws(()=>host.checkpoint({...next,pins:bad}),/1-2/);
    assert.deepEqual(view.status(),before);
  }
  const extra={tag,text:'用户确认'};
  host.checkpoint({...next,pins:[pins[0],extra]});
  const expected=[pins[1],pins[0],extra];
  assert.deepEqual(view.status().pins,expected);
  const first=draft();
  first.directions[0].refs.push(tag);
  first.directions[0].example+='由用户确认。';
  first.directions[1].example='锁定';
  assert.throws(()=>host.publishReport({round:1,draft:first}),/1-2/);
  first.directions[1].example=pins[1].text;
  assert.deepEqual(host.publishReport({round:1,draft:first}).pins,expected);
  host.post({round:1,revise:true,input:'  取消修改\n',source:'user'});
  assert.deepEqual(view.status().pins,[]);
  assert.deepEqual(view.status(1).pins,expected);
  assert.deepEqual(view.getReport(1).pins,expected);
  assert.deepEqual((await host.take('a')).context,[...task.context,{round:2,input:'  取消修改\n',source:'user',refs:[]}]);
  host.give({author:'a',round:2,wave:1,...items[0]});
  const last={...review,round:2,seen:['2-1'],novel:[]};
  assert.throws(()=>host.checkpoint({...last,pins:[pins[0]]}),/1-1/);
  host.checkpoint(last);
  const claim={text:'待确认',refs:['2-1']};
  const body={...draft(),judgment:claim,highlight:claim,tension:claim,
    directions:[{...draft().directions[0],example:'撤回',refs:claim.refs}]};
  assert.deepEqual(host.publishReport({round:2,draft:body}).pins,[]);
});

test('评审与投影均拒绝虚构、重复、不可见或带控制字符的保护句，失败不推进批次',async t=>{
  const {host,view}=await fixture(t);
  const state=view.status();
  for(const bad of [null,{},[null],[{}],[{...pins[0],tag:'1-3'}],[pins[0],pins[0]],
    ...[0,'','  ','\u2800','\u200b','\u202e','\ufe0f','只\u0000改','只\n改','只\u2060改',
      '<!--只改日期-->','![只改日期](图.svg)','[查看](只改日期)',
      '<span hidden>只改日期</span>','[图]: 只改日期.svg','<script>只改日期</script>']
      .map(text=>[{tag:'1-1',text}])]){
    assert.throws(()=>host.checkpoint({...review,pins:bad}));
    assert.deepEqual(view.status(),state);
    assert.throws(()=>buildPanorama({items,draft:draft(),pins:bad}));
  }
});

test('保护句逐字匹配同源体验或三项推断，表格转义保留原句',()=>{
  const report=buildPanorama({items,draft:draft(),pins});
  assert.ok(report.markdown.includes('款项\\|条件\\\\均锁定'));
  assert.deepEqual(report.pins,pins);
  assert.equal(report.directions[0].example,pins[1].text);
  for(const key of ['judgment','highlight','tension']){
    const body=draft();
    body.directions[0].example='改日期';
    body[key]={text:'要求只改日期。',refs:['1-2']};
    assert.throws(()=>buildPanorama({items,draft:body,pins}),/1-1/);
    body[key].refs.push('1-1');
    assert.deepEqual(buildPanorama({items,draft:body,pins}).pins,pins);
  }
});

test('标题、理由、错组、媒体和隐藏注释均不算可见证据',()=>{
  const body=draft(),phrase=pins[0].text;
  body.title=body.directions[0].name=body.directions[0].basis=phrase;
  body.directions[1].example+=phrase;
  body.media={text:phrase,refs:['1-1']};
  for(const example of ['<!--只改日期','&lt;!--只改日期--&gt;']){
    body.directions[0].example=example;
    assert.deepEqual(buildPanorama({items,draft:body,pins}).pins,pins);
  }
  for(const example of ['只改 日期','<!--只改日期-->','可见<!--\n只改日期\n-->',
    '<!-- --&gt;只改日期-->','<span hidden>只改日期</span>',
    '<script>只改日期</script>','[查看](只改日期)','![只改日期](图.svg)']){
    body.directions[0].example=example;
    assert.throws(()=>buildPanorama({items,draft:body,pins}),/1-1/);
  }
  body.directions[0].example=phrase;
  body.judgment.text='<!--';
  body.highlight.text='-->';
  assert.throws(()=>buildPanorama({items,draft:body,pins}),/1-1/);
  body.judgment.text='<!--只改日期--> 仍要只改日期';
  assert.deepEqual(buildPanorama({items,draft:body,pins}).pins,pins);
});

test('图片、链接目标、引用标签和定义不能代替正文，补正后仅交付一次',async t=>{
  const {host,view}=await fixture(t);
  host.checkpoint({...review,pins});
  const state=view.status(),body=draft();
  body.media={text:'![示意](只改日期.svg)',refs:['1-1']};
  for(const example of [
    '![图](只改日期.svg)','![图[只改日期]](图.svg)',
    '[查看](目录(旧)/只改日期)','![图](目录(旧)/只改日期.svg)',
    '![图](<目录)/只改日期.svg>)',
    '[查看](图 "标题)只改日期")',"![图](图 '只改日期')",'[查看](图 (只改日期))',
    '只改![图](图.svg)日期','只改[查看][图]日期'
  ]){
    body.directions[0].example=example;
    assert.throws(()=>host.publishReport({round:1,draft:body}),/1-1$/,example);
    assert.deepEqual(view.status(),state);
    assert.throws(()=>view.getReport(),/未发布/);
  }
  // 表格单元格不定义引用，陈列时反斜杠也会加倍。独立段落保留原始转义和定义。
  for(const example of [
    '[只改日期]: 图.svg','  [图]: 图.svg "只改日期"','[图]:\n  只改日期.svg',
    '[图]: 图.svg\n  "只改日期"','[图]: 图.svg "标题\n只改日期"','> [图]: 只改日期.svg',
    '[查看](目录\\)只改日期)','[查看][旧\\]只改日期]'
  ]){
    body.directions[0].example=example;
    assert.equal(view.previewReport({round:1,draft:body}).canDeliver,false,example);
    body.directions[0].example='确认变更。';
    body.judgment.text=example+'\n\n[旧\\]只改日期]: 旧.md';
    assert.throws(()=>host.publishReport({round:1,draft:body}),/1-1$/,example);
    assert.deepEqual(view.status(),state);
    assert.throws(()=>view.getReport(),/未发布/);
  }
  for(const example of ['![图][只改日期]','[查看][只改日期]']){
    body.directions[0].example=example;
    body.judgment.text='可能担心越权。';
    assert.equal(view.previewReport({round:1,draft:body}).canDeliver,false,example);
    body.judgment.text+='\n\n[只改日期]: 图.svg';
    assert.throws(()=>host.publishReport({round:1,draft:body}),/1-1$/,example);
    assert.deepEqual(view.status(),state);
    assert.throws(()=>view.getReport(),/未发布/);
  }
  body.directions[0].example='确认变更。';
  body.judgment.text='[查看][旧\\]只改日期]';
  assert.equal(view.previewReport({round:1,draft:body}).canDeliver,false);
  body.judgment.text+='\n\n[旧\\]只改日期]: 旧.md';
  assert.throws(()=>host.publishReport({round:1,draft:body}),/1-1$/);
  assert.deepEqual(view.status(),state);
  body.judgment.text='可能担心越权。';
  body.directions[0].example='![图](只改日期.svg) 确认后[只改日期](目录(旧)/说明 "查看")。';
  const sent=host.publishReport({round:1,draft:body});
  assert.equal(sent.canDeliver,true);
  assert.ok(sent.markdown.includes(body.media.text));
  assert.ok(sent.markdown.includes('款项\\|条件\\\\均锁定'));
  assert.equal(view.getReport().canDeliver,false);
  assert.throws(()=>host.publishReport({round:1,draft:body}),/已发布/);
});

test('相邻方括号后的链接只计可见文字，已定义的引用标签仍隐藏',async t=>{
  const {host,view}=await fixture(t);
  host.checkpoint({...review,pins});
  const state=view.status(),body=draft();
  for(const example of [
    '[说明][查看](只改日期.svg)','[说明][查看](目录(旧)/只改日期)',
    '[说明][查看](图 "只改日期")',
    '[说明][![图](图.svg)](只改日期.svg)'
  ]){
    body.directions[0].example=example;
    assert.throws(()=>host.publishReport({round:1,draft:body}),/1-1$/,example);
    assert.deepEqual(view.status(),state);
    assert.throws(()=>view.getReport(),/未发布/);
  }
  body.directions[0].example='[说明][查看][只改日期]';
  assert.equal(view.previewReport({round:1,draft:body}).canDeliver,false);
  body.tension.text='[只改日期]: 图.svg';
  assert.throws(()=>host.publishReport({round:1,draft:body}),/1-1$/);
  assert.deepEqual(view.status(),state);
  assert.throws(()=>view.getReport(),/未发布/);
  body.directions[0].example='[说明][只改日期](说明.md)';
  assert.throws(()=>host.publishReport({round:1,draft:body}),/1-1$/);
  assert.deepEqual(view.status(),state);
  body.tension.text='由谁确认？';
  assert.equal(host.publishReport({round:1,draft:body}).canDeliver,true);
  assert.equal(view.getReport().canDeliver,false);
  assert.throws(()=>host.publishReport({round:1,draft:body}),/已发布/);
});

test('相邻引用式链接保留第二段可见文字，隐藏标签和地址仍不能交付',async t=>{
  const {host,view}=await fixture(t);
  host.checkpoint({...review,pins});
  const state=view.status(),body=draft();
  body.tension.text='[a]: a.md\n[b]: b.md\n[只改日期]: c.md';
  for(const example of [
    '[说明][a][查看][只改日期]','[说明][a][查看](只改日期.svg)',
    '![图][只改日期][查看][b]','![只改日期][a][查看][b]'
  ]){
    body.directions[0].example=example;
    assert.throws(()=>host.publishReport({round:1,draft:body}),/1-1$/,example);
    assert.deepEqual(view.status(),state);
    assert.throws(()=>view.getReport(),/未发布/);
  }
  body.tension.text='[a]: a.md\n[b]: b.md';
  body.directions[0].example='[说明][a][只改日期][b]';
  assert.equal(host.publishReport({round:1,draft:body}).canDeliver,true);
  assert.equal(view.getReport().canDeliver,false);
  assert.throws(()=>host.publishReport({round:1,draft:body}),/已发布/);
});

test('折叠引用后的链接只计可见文字，隐藏标签不能消耗交付许可',async t=>{
  const {host,view}=await fixture(t);
  host.checkpoint({...review,pins});
  const state=view.status(),body=draft();
  body.tension.text='[说明]: a.md\n[查看]: b.md\n[只改日期]: c.md';
  for(const example of [
    '[说明][][查看][只改日期]','![说明][][查看][只改日期]',
    '[说明][][查看][][查看][只改日期]','[未定义][][只改日期]'
  ]){
    body.directions[0].example=example;
    assert.throws(()=>host.publishReport({round:1,draft:body}),/1-1$/,example);
    assert.deepEqual(view.status(),state);
    assert.throws(()=>view.getReport(),/未发布/);
  }
  body.judgment.text='\\[说明][][只改日期]';
  assert.throws(()=>host.publishReport({round:1,draft:body}),/1-1$/);
  assert.deepEqual(view.status(),state);
  body.directions[0].example='[说明][][只改日期][查看]';
  assert.equal(host.publishReport({round:1,draft:body}).canDeliver,true);
  assert.equal(view.getReport().canDeliver,false);
  assert.throws(()=>host.publishReport({round:1,draft:body}),/已发布/);
});

test('引用块内的续行地址和标题不能代替正文，补正后仅交付一次',async t=>{
  const {host,view}=await fixture(t);
  host.checkpoint({...review,pins});
  const state=view.status(),body=draft();
  body.directions[0].example='确认变更。';
  for(const definition of [
    '> [图]: 图.svg\n> "只改日期"','> [图]:\n> 只改日期.svg',
    "> > [图]:\r\n> > <图.svg>\r\n> > '只改日期'",'> [图]:\n> 图.svg\n> (只改日期)'
  ]){
    body.judgment.text=definition;
    assert.throws(()=>host.publishReport({round:1,draft:body}),/1-1$/,definition);
    assert.deepEqual(view.status(),state);
    assert.throws(()=>view.getReport(),/未发布/);
  }
  body.judgment.text+='\n> [说明]: 说明.md\n> 确认后只改日期。';
  assert.equal(host.publishReport({round:1,draft:body}).canDeliver,true);
  assert.equal(view.getReport().canDeliver,false);
  assert.throws(()=>host.publishReport({round:1,draft:body}),/已发布/);
});

test('列表中的引用定义及续行不算正文，补正后仅交付一次',async t=>{
  const {host,view}=await fixture(t);
  host.checkpoint({...review,pins});
  const state=view.status(),body=draft();
  body.directions[0].example='确认变更。';
  for(const definition of [
    '- [图]: 只改日期.svg','+ [只改日期]: 图.svg','* [图]: 图.svg "只改日期"',
    '1. [图]:\n   只改日期.svg','12) [图]: 图.svg\n    (只改日期)',
    '> - 2. [图]:\r\n>      <图.svg>\r\n>      "只改日期"',
    '- > + > [图]:\n  >   > 只改日期.svg'
  ]){
    body.judgment.text=definition;
    assert.throws(()=>host.publishReport({round:1,draft:body}),/1-1$/,definition);
    assert.deepEqual(view.status(),state);
    assert.throws(()=>view.getReport(),/未发布/);
  }
  body.judgment.text+='\n\n确认后只改日期。';
  assert.equal(host.publishReport({round:1,draft:body}).canDeliver,true);
  assert.equal(view.getReport().canDeliver,false);
  assert.throws(()=>host.publishReport({round:1,draft:body}),/已发布/);
});

test('未解析的引用和有效链接文字均可见，列表定义同样参与解析',async t=>{
  const {host,view}=await fixture(t);
  host.checkpoint({...review,pins});
  const state=view.status(),body=draft();
  body.directions[0].example='确认变更。';
  body.judgment.text='[说明][只改日期][b]';
  body.media={text:'[其他]: b.md',refs:['1-1']};
  checkDefinition(host,view,state,body,false);
  for(const [example,definitions] of [
    ['[说明][只改日期][b]','- [只改日期]: a.md\n- [b]: b.md'],
    ['[说明][只改日期](b.md)','> 1) [只改日期]: a.md'],
    ['[说明][查看][只改日期]','+ [只改日期]: b.md'],
    ['[说明][][查看][只改日期]','1. [说明]: a.md\n2. [只改日期]: b.md'],
    ['[说明]![只改日期][b]','* [b]: b.md'],
    ['[说明][只改][b]日期','[b]: b.md']
  ]){
    body.judgment.text=example;
    body.media={text:definitions,refs:['1-1']};
    assert.throws(()=>host.publishReport({round:1,draft:body}),/1-1$/,example);
    assert.deepEqual(view.status(),state);
    assert.throws(()=>view.getReport(),/未发布/);
  }
  body.judgment.text='[说明][只改日期][b]';
  body.media.text='    [只改日期]: 代码示例.md\n\n> 1. - [B]: b.md';
  const preview=view.previewReport({round:1,draft:body});
  assert.equal(preview.canDeliver,false);
  assert.deepEqual(view.status(),state);
  body.media.text='[b]: b.md';
  const sent=host.publishReport({round:1,draft:body});
  assert.equal(sent.canDeliver,true);
  assert.ok(sent.markdown.includes(body.judgment.text));
  assert.equal(view.getReport().canDeliver,false);
  assert.throws(()=>host.publishReport({round:1,draft:body}),/已发布/);
});

test('列表续行的定义隐藏地址并参与引用解析，独立缩进的代码不定义标签',async t=>{
  const {host,view}=await fixture(t);
  host.checkpoint({...review,pins});
  const state=view.status(),body=draft();
  body.directions[0].example='确认变更。';
  body.judgment.text='[说明][只改日期][b]';
  for(const definition of [
    '12) 说明\n\n    [只改日期]: a.md',
    '12) 说明\n\n\t[只改日期]: a.md',
    '- 外层\n  + 内层\n\n    [只改日期]: a.md',
    '> 12. 说明\r\n>\r\n>     [只改日期]: a.md',
    '12) > 说明\n    >\n    > [只改日期]: a.md'
  ]){
    body.media={text:definition+'\n\n[b]: b.md',refs:['1-1']};
    assert.throws(()=>host.publishReport({round:1,draft:body}),/1-1$/,definition);
    assert.deepEqual(view.status(),state);
    assert.throws(()=>view.getReport(),/未发布/);
  }
  body.judgment.text='12) 说明\n\n    [图]:\n        只改日期.svg';
  assert.throws(()=>host.publishReport({round:1,draft:body}),/1-1$/);
  assert.deepEqual(view.status(),state);
  body.judgment.text='[说明][只改日期][b]';
  body.media.text='12) 说明\n\n列表之外\n\n    [只改日期]: 示例.md\n\n- 说明\n\n  [b]: b.md';
  assert.equal(host.publishReport({round:1,draft:body}).canDeliver,true);
  assert.equal(view.getReport().canDeliver,false);
  assert.throws(()=>host.publishReport({round:1,draft:body}),/已发布/);
});

test('引用定义的地址和标题不能跨列表项，补正续行后仅交付一次',async t=>{
  const {host,view}=await fixture(t);
  host.checkpoint({...review,pins});
  const state=view.status(),body=draft();
  body.directions[0].example='确认变更。';
  body.judgment.text='[说明][只改日期][b]';
  for(const text of [
    '- [b]:\n- [只改日期]: a.md','> 1. [b]:\r\n> 2. [只改日期]: a.md',
    '12) 说明\n\n    [b]:\n13) [只改日期]: a.md\n\n[b]: b.md',
    '- [b]: b.md "标题\n- [只改日期]: a.md',
    '- [b]: b.md "标题\\\n- [只改日期]: a.md'
  ]){
    body.media={text,refs:['1-1']};
    assert.throws(()=>host.publishReport({round:1,draft:body}),/1-1$/,text);
    assert.deepEqual(view.status(),state);
    assert.throws(()=>view.getReport(),/未发布/);
  }
  for(const text of ['- [b]:\n- 说明','- 外层\n  + [b]:\n  + 说明','- > [b]:\n> b.md']){
    body.media.text=text;
    checkDefinition(host,view,state,body,false);
  }
  body.media.text='12) [b]:\n   b.md';
  checkDefinition(host,view,state,body,true);
  body.media.text='- [a]:\n- [b]: b.md';
  assert.equal(view.previewReport({round:1,draft:body}).canDeliver,false);
  assert.deepEqual(view.status(),state);
  for(const definition of ['12) [图]: 图.svg\n\t"只改日期"','> - [图]: 图.svg "标题\r\n>   只改日期"']){
    body.judgment.text=definition;
    assert.throws(()=>host.publishReport({round:1,draft:body}),/1-1$/,definition);
    assert.deepEqual(view.status(),state);
  }
  body.judgment.text='12) [图]: 图.svg\n"只改日期"';
  assert.throws(()=>host.publishReport({round:1,draft:body}),/1-1$/);
  assert.deepEqual(view.status(),state);
  body.judgment.text='12) [图]: 图.svg\n\n"只改日期"';
  assert.equal(view.previewReport({round:1,draft:body}).canDeliver,false);
  assert.deepEqual(view.status(),state);
  body.judgment.text='[说明][只改日期][b]';
  body.media.text='> 12) [b]:\r\n>     b.md\r\n>     "标题"';
  const sent=host.publishReport({round:1,draft:body});
  assert.equal(sent.canDeliver,true);
  assert.ok(sent.markdown.includes(body.media.text));
  assert.equal(view.getReport().canDeliver,false);
  assert.throws(()=>host.publishReport({round:1,draft:body}),/已发布/);
});

test('后续引用只采信隐藏区间外有地址的定义，补正后仅交付一次',async t=>{
  const {host,view}=await fixture(t);
  host.checkpoint({...review,pins});
  const state=view.status(),body=draft();
  body.directions[0].example='确认变更。';
  body.judgment.text='[说明][只改日期][b]';
  for(const text of [
    '[b]:','12)      [b]: b.md','> 12) 说明\n\n>     [b]: b.md',
    '- [b]:\n  <!--\n  [b]: b.md\n  -->',
    '- [b]:\n  <!--\n  b.md\n  -->尾注',
    '> 1. [b]:\r\n>    <span hidden>b.md</span>',
    '<!--\n[b]: b.md\n-->','&lt;!--\n[b]: b.md\n--&gt;',
    '<script>\n[b]: b.md\n</script>','<div hidden>\n[b]: b.md\n</div>',
    '![图\n[b]: b.md\n](图.svg)','[图]: 图.svg "标题\n[b]: b.md\n"',
    '[查看](图.svg "标题\n[b]: b.md\n")'
  ]){
    body.media={text,refs:['1-1']};
    checkDefinition(host,view,state,body,false);
  }
  for(const text of ['[b]: <!--b.md-->','[b]: &lt;!--b.md--&gt;']){
    body.media.text=text;
    checkDefinition(host,view,state,body,true);
  }
  body.tension.text+='<!--';
  body.media.text='[b]: b.md\n-->';
  checkDefinition(host,view,state,body,true);
  body.tension.text='由谁确认？\n\n<!--';
  checkDefinition(host,view,state,body,false);
  body.media.text='-->\n\n[b]: b.md';
  assert.equal(host.publishReport({round:1,draft:body}).canDeliver,true);
  assert.equal(view.getReport().canDeliver,false);
  assert.throws(()=>host.publishReport({round:1,draft:body}),/已发布/);
});

test('形似 HTML 标签的尖括号地址仍定义引用，补正正文后仅交付一次',async t=>{
  const {host,view}=await fixture(t);
  host.checkpoint({...review,pins});
  const state=view.status(),body=draft();
  body.directions[0].example='确认变更。';
  body.judgment.text='[说明][只改日期](说明.md)';
  for(const text of [
    '[只改日期]: </docs>','[只改日期]: <docs> "说明"',
    '> 1. [只改日期]:\r\n>    </docs>\r\n>    "说明"'
  ]){
    body.media={text,refs:['1-1']};
    assert.throws(()=>host.publishReport({round:1,draft:body}),/1-1$/,text);
    assert.deepEqual(view.status(),state);
    assert.throws(()=>view.getReport(),/未发布/);
  }
  body.judgment.text+=' 确认后只改日期。';
  const sent=host.publishReport({round:1,draft:body});
  assert.equal(sent.canDeliver,true);
  assert.ok(sent.markdown.includes(body.media.text));
  assert.equal(view.getReport().canDeliver,false);
  assert.throws(()=>host.publishReport({round:1,draft:body}),/已发布/);
});

test('后续链接可引用尖括号地址，隐藏片段中的同形地址无效',async t=>{
  const {host,view}=await fixture(t);
  host.checkpoint({...review,pins});
  const state=view.status(),body=draft();
  body.directions[0].example='确认变更。';
  body.judgment.text='[说明][只改日期][b]';
  for(const text of [
    '[b]: <!--</docs>-->','[b]: <span hidden> </docs> </span>',
    '[b]: <span> <!--b.md--> </span>','[b]: <docs>尾注','[b]: <docs> 尾注'
  ]){
    body.media={text,refs:['1-1']};
    checkDefinition(host,view,state,body,false);
  }
  body.media.text='- [b]:\n  <docs>';
  checkDefinition(host,view,state,body,true);
  body.media.text='[b]: </docs>';
  assert.equal(host.publishReport({round:1,draft:body}).canDeliver,true);
  assert.equal(view.getReport().canDeliver,false);
  assert.throws(()=>host.publishReport({round:1,draft:body}),/已发布/);
});

test('定义地址中的隐藏标签按地址解析，真实隐藏容器仍隔离正文',async t=>{
  const {host,view}=await fixture(t);
  host.checkpoint({...review,pins});
  const state=view.status(),body=draft();
  body.directions[0].example='确认变更。';
  body.judgment.text='[说明][只改日期](说明.md)';
  // 行首 style 会开启 HTML 块，写在冒号后才是此处的定义地址。
  body.media={text:'> 1. [只改日期]:\r\n>    <style>',refs:['1-1']};
  assert.equal(view.previewReport({round:1,draft:body}).canDeliver,false);
  assert.deepEqual(view.status(),state);
  for(const text of [
    '[只改日期]: <template>','[只改日期]: <script> "说明"',
    '> 1. [只改日期]: <style>','- [只改日期]: <span hidden>'
  ]){
    body.media={text,refs:['1-1']};
    assert.throws(()=>host.publishReport({round:1,draft:body}),/1-1$/,text);
    assert.deepEqual(view.status(),state);
    assert.throws(()=>view.getReport(),/未发布/);
  }
  for(const text of [
    '<template>\n[图]: <template>\n只改日期\n</template></template>',
    '[图]: <template>只改日期</template>','[图]: <span hidden> 只改日期 </span>'
  ]){
    body.judgment.text=text;
    assert.throws(()=>host.publishReport({round:1,draft:body}),/1-1$/,text);
    assert.deepEqual(view.status(),state);
  }
  body.judgment.text='[图]: <template>\n\n确认后只改日期。';
  const sent=host.publishReport({round:1,draft:body});
  assert.equal(sent.canDeliver,true);
  assert.ok(sent.markdown.includes(body.judgment.text));
  assert.equal(view.getReport().canDeliver,false);
  assert.throws(()=>host.publishReport({round:1,draft:body}),/已发布/);
});

test('表格中的定义样式不能遮蔽隐藏容器，闭合后补正仅交付一次',async t=>{
  const {host,view}=await fixture(t);
  host.checkpoint({...review,pins});
  const state=view.status(),body=draft();
  for(const example of [
    '[图]: <span hidden>\n只改日期</span>',
    '> - [图]:\r\n>   <script>\r\n只改日期</script>',
    '[图]: 图.svg "<span hidden>"\n只改日期</span>'
  ]){
    body.directions[0].example=example;
    assert.throws(()=>host.publishReport({round:1,draft:body}),/1-1$/,example);
    assert.deepEqual(view.status(),state);
    assert.throws(()=>view.getReport(),/未发布/);
  }
  body.judgment.text='[说明][只改日期][b]';
  body.directions[0].example='[图]: <template>';
  body.highlight.text='[b]: b.md\n</template>';
  assert.equal(view.previewReport({round:1,draft:body}).canDeliver,false);
  body.judgment.text='![只改日期][b]';
  assert.throws(()=>host.publishReport({round:1,draft:body}),/1-1$/);
  assert.deepEqual(view.status(),state);
  assert.throws(()=>view.getReport(),/未发布/);
  body.judgment.text='确认变更。';
  body.directions[0].example='[图]: <span hidden>\n只改日期</span> 确认后只改日期。';
  body.highlight.text='可以锁定。';
  const sent=host.publishReport({round:1,draft:body});
  assert.equal(sent.canDeliver,true);
  assert.ok(sent.markdown.includes('[图]: <span hidden> 只改日期</span> 确认后只改日期。'));
  assert.equal(view.getReport().canDeliver,false);
  assert.throws(()=>host.publishReport({round:1,draft:body}),/已发布/);
});

test('引用地址和标题按 GFM 的同一行与续行规则解析，补正后仅交付一次',async t=>{
  const {host,view}=await fixture(t);
  host.checkpoint({...review,pins});
  const state=view.status(),body=draft();
  body.directions[0].example='确认变更。';
  body.judgment.text='[说明][只改日期][b]';
  for(const text of [
    '[b]: <docs> "说明" 尾注',"[b]: b.md '说明'尾注",'[b]: b.md 尾注',
    '[b]: <目录/图>尾注','[b]: <docs>"说明"','[b]: <docs> "未闭合',
    '[b]: <docs','[b]: 目录(旧','[b]: b.md "说明\\"',
    '[b]: b.md (说明) 尾注','[b]: b.md "标题\n续行" 尾注',
    '[b]: <template> "说明" 尾注'
  ]){
    body.media={text,refs:['1-1']};
    checkDefinition(host,view,state,body,false);
  }
  for(const text of [
    '[b]: b.md (说明(续)','> - [b]:\n>   <docs>\n>   "说明" 尾注',
    '[b]: <template>',"[b]: b.md '说明'  ",'[b]: b.md (说明)','[b]: b.md "标题\n续行"',
    '[b]: 目录(旧)/图 "带\\"引号"','[b]: <docs> (说明\\)续)'
  ]){
    body.media.text=text;
    checkDefinition(host,view,state,body,true);
  }
  body.media.text='> - [b]:\r\n>   <docs>\r\n>   "说明"\t';
  assert.equal(host.publishReport({round:1,draft:body}).canDeliver,true);
  assert.equal(view.getReport().canDeliver,false);
  assert.throws(()=>host.publishReport({round:1,draft:body}),/已发布/);
});

test('图片和链接不能跨表格单元格，完整地址、说明和定义仍隐藏',async t=>{
  const {host,view}=await fixture(t);
  host.checkpoint({...review,pins});
  const state=view.status(),body=draft();
  for(const [open,close] of [
    ['![图','](图.svg)'],['![图](目录(旧)/',')'],['[查看][',']'],
    ['[图]: 图.svg "标题','"'],['[查看](图 "标题)','")']
  ]){
    body.directions[0].name=open;
    body.directions[0].example='只改日期'+close;
    assert.equal(view.previewReport({round:1,draft:body}).canDeliver,false,open);
    body.directions[0].example='确认变更。';
    body.judgment.text=open+'只改日期'+close+'\n\n[只改日期]: 图.svg';
    assert.throws(()=>host.publishReport({round:1,draft:body}),/1-1$/,open);
    assert.deepEqual(view.status(),state);
    assert.throws(()=>view.getReport(),/未发布/);
  }
  body.directions[0].example+='[只改日期][说明]';
  body.tension.text+='\n\n[说明]: 说明.md';
  assert.equal(host.publishReport({round:1,draft:body}).canDeliver,true);
  assert.throws(()=>host.publishReport({round:1,draft:body}),/已发布/);
});

test('跨字段隐藏的同源保护句不能发布，闭合后补正仍可交付一次',async t=>{
  const {host,view}=await fixture(t);
  host.checkpoint({...review,pins});
  const state=view.status();
  const body=draft();
  for(const [open,close] of [
    ['&lt;!--','--&gt;'],['&lt;!-- <!-- --&gt;','--> --&gt;'],
    ['<script>','</script>'],['<style>','</style>']
  ]){
    body.judgment.text='可能担心越权。'+open;
    body.highlight.text=close+pins[1].text;
    assert.equal(view.previewReport({round:1,draft:body}).canDeliver,false,open);
    assert.deepEqual(view.status(),state);
  }
  // 独立的 HTML 块可以跨段落隐藏整张表，行内未闭合的 script/style 在段落结束时关闭。
  for(const [open,close] of [
    ['\n\n<!--','-->'],['<div hidden>','</div>'],['\n\n<script>','</script>'],
    ['\n\n<style>','</style>'],['<template>','</template>'],
    ['&lt;!-- <div hidden> --&gt;','</div>']
  ]){
    body.judgment.text='可能担心越权。'+open;
    body.highlight.text=close+pins[1].text;
    assert.throws(()=>host.publishReport({round:1,draft:body}),/1-1$/,open);
    assert.deepEqual(view.status(),state);
    assert.throws(()=>view.getReport(),/未发布/);
  }
  body.tension.text='是否'+pins[0].text+'？';
  assert.equal(host.publishReport({round:1,draft:body}).canDeliver,true);
  assert.equal(view.getReport().canDeliver,false);
  assert.throws(()=>host.publishReport({round:1,draft:body}),/已发布/);
});

test('表格单元格关闭嵌套隐藏容器，仅闭合后的完整原句有效',()=>{
  const body=draft();
  const [later,first]=body.directions;
  first.example+='<div hidden><span hidden>';
  later.name+='</span>';
  later.example+='</div>只改<!--省略-->日期';
  assert.deepEqual(buildPanorama({items,draft:body,pins}).pins,pins);
  later.example='<div hidden>'+later.example;
  assert.throws(()=>buildPanorama({items,draft:body,pins}),/1-1/);
  later.example+=pins[0].text;
  assert.deepEqual(buildPanorama({items,draft:body,pins}).pins,pins);
});

test('CLI 录入的保护句约束发布，漏句可补正，结束后只读回看原快照',async t=>{
  const {id,host,view}=await fixture(t);
  const cli=fileURLToPath(new URL('../experiments/native.mjs',import.meta.url));
  const result=spawnSync(process.execPath,[cli,'checkpoint',id,'1','1','-'],
    {input:JSON.stringify({...review,pins}),encoding:'utf8',timeout:5000});
  assert.equal(result.status,0,result.stderr);
  const state=view.status();
  assert.deepEqual(state.pins,pins);
  const body=draft();
  body.directions[0].example='只改';
  assert.throws(()=>host.publishReport({round:1,draft:{...body,pins:[]}}));
  assert.throws(()=>host.publishReport({round:1,draft:body,pins:[]}),/1-1/);
  assert.deepEqual(view.status(),state);
  assert.throws(()=>view.getReport(),/未发布/);
  const sent=host.publishReport({round:1,draft:draft()});
  assert.equal(sent.canDeliver,true);
  assert.deepEqual(sent.pins,pins);
  sent.pins[0].text='篡改';
  assert.throws(()=>host.publishReport({round:1,draft:draft()}),/已发布/);
  host.end();
  assert.deepEqual(view.getReport().pins,pins);
  assert.equal(view.getReport().canDeliver,false);
});

test('基准逐题校验显式保护句，critical 独立标记来源',()=>{
  const input={id:'变更',items,draft:draft(),critical:['1-1'],groups:[]};
  const [plain,protectedCase]=metrics([input,{...input,id:'锁定',pins:[pins[1]]}]).cases;
  assert.deepEqual(plain.pins,[]);
  assert.deepEqual(protectedCase.pins,[pins[1]]);
  assert.deepEqual(plain.critical,protectedCase.critical);
  assert.equal(plain.markdown,protectedCase.markdown);
  input.draft.directions[1].example='锁定';
  assert.throws(()=>metrics([{...input,pins}]),/1-2/);
});
