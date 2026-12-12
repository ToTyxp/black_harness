import test from 'node:test';
import assert from 'node:assert/strict';
import {createNativeSession,openNativeSession} from '../experiments/native-bus.mjs';

async function fixture(t,phrase='只改日期'){
  const id=createNativeSession({panorama:true});
  const host=openNativeSession(id),view=openNativeSession(id,undefined,true);
  t.after(host.close);
  t.after(view.close);
  host.post({round:0,input:'改动范围'});
  await host.take('a');
  const {tags}=host.giveMany({author:'a',round:1,wave:1,items:[
    {title:'日期',sample:'用户要求'+phrase},{title:'付款',sample:'款项仍要确认'}
  ]});
  const [a,b]=tags;
  host.checkpoint({round:1,wave:1,action:'finish',reason:'范围明确',seen:tags,novel:tags,
    pins:[{tag:a,text:phrase}]});
  const state=view.status();
  const draft={
    title:'变更复核',
    judgment:{text:'明确范围。',refs:[a]},
    highlight:{text:'确认范围。',refs:[b]},
    tension:{text:'是否确认？',refs:[a,b]},
    directions:[
      {name:'日期',example:'确认变更',basis:'范围',refs:[a],relevance:0.4},
      {name:'付款',example:'复核金额',basis:'权限',refs:[b],relevance:0.9}
    ]
  };
  const input={round:1,draft};
  function reject(){
    assert.throws(()=>view.previewReport(input),/缺少同源可见保护句 1-1$/,draft.judgment.text);
    assert.throws(()=>host.publishReport(input),/缺少同源可见保护句 1-1$/,draft.judgment.text);
    assert.deepEqual(view.status(),state);
    assert.throws(()=>view.getReport(),/未发布/);
  }
  function deliver(){
    const preview=view.previewReport(input);
    assert.equal(preview.canDeliver,false);
    assert.deepEqual(view.status(),state);
    const sent=host.publishReport({...input,previewId:preview.previewId});
    assert.equal(sent.markdown,preview.markdown);
    assert.equal(sent.canDeliver,true);
    assert.deepEqual(view.getReport(),{...sent,canDeliver:false});
    assert.throws(()=>host.publishReport(input),/已发布/);
    return sent.markdown;
  }
  return {draft,reject,deliver};
}

test('普通段落中的伪定义不能遮蔽 hidden 属性，补正后预览和发布一致',async t=>{
  const {draft,reject,deliver}=await fixture(t);
  draft.judgment.text='变更说明\n[图]: <span hidden>\n只改日期</span>';
  reject();
  draft.judgment.text+=' 确认后只**改**`日期`。';
  assert.ok(deliver().includes(draft.judgment.text));
});

test('媒体围栏内的示例不定义引用，正文保留真实引用链接的文字',async t=>{
  const {draft,reject,deliver}=await fixture(t);
  draft.judgment.text='[说明][只改日期][b]';
  draft.media={text:'[只改日期]: a.md\n\n[b]: b.md',refs:['1-1']};
  reject();
  draft.media.text='```md\n[只改日期]: a.md\n```\n\n[b]: b.md';
  const markdown=deliver();
  assert.ok(markdown.includes(draft.judgment.text));
  assert.ok(markdown.includes(draft.media.text));
});

test('地址、图片说明、注释、隐藏节点和跨隐藏区间的碎片均不能交付',async t=>{
  const {draft,reject,deliver}=await fixture(t);
  for(const text of [
    '![只改日期](图.svg)','![示意](只改日期.svg)','[说明](只改日期.md "只改日期")',
    'https://example.org/只改日期','<https://example.org/只改日期>',
    '![只改日期][图]\n\n[图]: 图.svg','<!-- 只改日期 -->','只改<!--注释-->日期',
    '只改<span hidden>示例</span>日期','只改![图](图.svg)日期','只改\n\n日期',
    '<script>只改日期</script>','<style>只改日期</style>','<template>只改日期</template>',
    '<span style="display: none">只改日期</span>','<details>只改日期</details>',
    '<span aria-hidden="true">只改日期</span>','<span style="opacity:0">只改日期</span>',
    '<span title="只改日期">说明</span>','## 只改日期'
  ]){
    draft.judgment.text=text;
    reject();
  }
  draft.judgment.text='> **操作** 只改[日期][说明]，金额不动。\n\n[说明]: 变更.md';
  assert.ok(deliver().includes(draft.judgment.text));
});

test('原生 HTML 块闭合后的实体归属正文',async t=>{
  const {draft,reject,deliver}=await fixture(t);
  draft.judgment.text='<div hidden>只改&#26085;期</div>';
  reject();
  draft.judgment.text+='只改&#26085;期';
  assert.ok(deliver().includes(draft.judgment.text));
});

test('按排序和转义后的实际表格定位同源字段，不借用标题、媒体、邻列或其他来源',async t=>{
  const {draft,reject,deliver}=await fixture(t);
  const [date,payment]=draft.directions;
  draft.title=date.name=date.basis=payment.example=draft.highlight.text='只改日期';
  draft.media={text:'只改日期',refs:['1-1']};
  draft.judgment.text='只改';
  date.example='日期';
  reject();
  date.example='🗓️ | **只改**日期';
  assert.ok(deliver().includes('| 只改日期 | 🗓️ \\| **只改**日期 | 1 |'));
});

test('混排正文中的 GFM 表格保留转义、实体和行内代码，不能跨单元格凑句',async t=>{
  const {draft,reject,deliver}=await fixture(t,'日期|金额&条件');
  draft.tension.text='复核\r\n\r\n| 范围 | 保留 |\r\n|---|---|\r\n| 日期\\| | 金额&amp;条件 |';
  reject();
  draft.tension.text+='\r\n| 日期\\|**金额**&amp;`条件` | ![图](图.svg) |';
  assert.ok(deliver().includes(draft.tension.text));
});
