import test from 'node:test';
import assert from 'node:assert/strict';
import {mkdtempSync,readFileSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {readSample,prepareSample,samplePrompt} from '../experiments/samples.mjs';
import {settings} from '../experiments/settings.mjs';

test('形式是自由文本，完整样品可以包含程序轨迹、诗句和图解',()=>{
  const body='草稿 | 两个未来\n试走 → 带回一笔 → 两个未来都保留';
  const sample=readSample('工作室|试错|双线叙事图|两条路同时存在\n'+body);
  assert.equal(sample.sample,body);
  assert.equal(sample.proposal.action,'双线叙事图');
  const next=samplePrompt({idea:'自由写代码',history:[{text:'不想开口说话'}]},null,[],body);
  for(const s of [body,'不想开口说话','自由写代码'])assert.ok(next.includes(s));
});
test('拍谱可伴随场景但不能取代场景，网页不能代替样品',()=>{
  const line='站台|重逢|声景|回到那趟夜车\n';
  for(const bad of ['','拍谱：咚·哒·','<body>网站</body>','<script src=x></script>'])
    assert.throws(()=>readSample(line+bad));
  const dir=mkdtempSync(join(tmpdir(),'sound-'));
  const body='列车过桥的响声由远及近。广播突然安静，月台上只剩熟悉的脚步。';
  const a=prepareSample(line+body+'\n拍谱：咚·哒·',dir,'take',settings);
  const b=prepareSample(line+body,dir,'still',settings);
  assert.equal(a.sample,body);
  assert.notEqual(a.hash,b.hash);
  assert.equal(readFileSync(join(dir,'take.wav')).toString('ascii',0,4),'RIFF');
});
