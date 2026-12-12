import test from 'node:test';
import assert from 'node:assert/strict';
import {spawnSync} from 'node:child_process';
import {mkdtempSync,readFileSync,rmSync,writeFileSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {fileURLToPath} from 'node:url';
import {metrics} from '../benchmarks/panorama.mjs';
import {buildPanorama} from '../experiments/panorama.mjs';

function fixture(){
  const items=['A\t😀　B','𠮷\r\n🌊','e\u0301','五'].map((sample,i)=>({
    sample,title:'不计入阅读量',tag:['1-9','1-2','1-3','1-4'][i]
  }));
  const draft={
    title:'复核',
    judgment:{text:'可能有冲突。',refs:['1-2']},
    highlight:{text:'可撤销。',refs:['1-4']},
    tension:{text:'先问还是先填？',refs:['1-3','1-9']},
    directions:[
      {name:'暂停',example:'冲突时询问',basis:'先确认',refs:['1-9','1-3'],relevance:0.5},
      {name:'回退',example:'一键撤销',basis:'先试填',refs:['1-4','1-2'],relevance:1}
    ],
    media:{text:'```\n填 → 撤销 🔙\n```',refs:['1-4']}
  };
  return {id:'短题',items,draft,groups:[['1-2','1-9'],['1-4']],critical:['1-3','1-2']};
}

test('逐份与去重只计正文码点，独立对照舍去晚到的稿件，报告计完整 Markdown',()=>{
  const input=fixture();
  const before=structuredClone(input);
  const {cases:[row],semanticFidelity}=metrics([input]);
  assert.deepEqual(input,before);
  assert.deepEqual(row.deduplicatedTags,['1-9','1-3','1-4']);
  const report=buildPanorama(input);
  assert.equal(row.markdown,report.markdown);
  for(const key of ['directions','judgment','tension','highlight','media'])
    assert.deepEqual(row[key],report[key]);
  const panorama=report.markdown.match(/\S/gu).length;
  assert.deepEqual(row.reading,{individual:8,deduplicated:6,panorama,compression:1-panorama/8});
  assert.deepEqual(row.coverage,{total:4,traceable:4,rate:1,tags:['1-9','1-2','1-3','1-4']});
  assert.deepEqual(row.critical,[
    {tag:'1-3',direction:'暂停',position:2},{tag:'1-2',direction:'回退',position:1}
  ]);
  assert.match(semanticFidelity,/独立模型评审/);
  input.groups=[];
  const [all]=metrics([input]).cases;
  assert.equal(all.reading.deduplicated,8);
  assert.equal(all.markdown,row.markdown);
});

test('总压缩率按总阅读量计算，同编号的不同题目分别回溯',()=>{
  const second=fixture();
  second.id=2;
  second.items[0].sample='正文 '.repeat(1000);
  second.groups=[['1-4','1-3','1-2']];
  second.critical=['1-2'];
  second.draft.directions[1].relevance=0;
  const {cases,total}=metrics([fixture(),second]);
  const panorama=cases[0].reading.panorama+cases[1].reading.panorama;
  assert.deepEqual(total.reading,{individual:2013,deduplicated:2008,panorama,compression:1-panorama/2013});
  assert.deepEqual(total.coverage,{total:8,traceable:8,rate:1});
  assert.deepEqual(total.critical,[
    {id:'短题',tag:'1-3',direction:'暂停',position:2},
    {id:'短题',tag:'1-2',direction:'回退',position:1},
    {id:2,tag:'1-2',direction:'回退',position:2}
  ]);
});

test('不从草稿补造对照组，拒绝未知、重复来源和投影失败的题目',()=>{
  for(const invalid of [null,{},[]])assert.throws(()=>metrics(invalid));
  for(const groups of [undefined,null,['1-2'],[[]],[['1-5']],[['1-2','1-2']],[['1-2'],['1-9','1-2']]])
    assert.throws(()=>metrics([{...fixture(),groups}]),/对照/);
  for(const critical of [undefined,'1-3',['1-5'],['1-2','1-2']])
    assert.throws(()=>metrics([{...fixture(),critical}]),/critical|关键来源/);
  const invalid=fixture();
  invalid.draft.directions[0].refs.pop();
  assert.throws(()=>metrics([fixture(),invalid]),/未覆盖/);
});

test('单题原稿全为 Unicode 空白时，拒绝整份对照且不输出部分统计',()=>{
  const blank=fixture();
  blank.id='空题';
  for(const item of blank.items)item.sample='\u0085';
  assert.throws(()=>metrics([blank]),/非空白/);
  const input=JSON.stringify([fixture(),blank]);
  const cli=fileURLToPath(new URL('../benchmarks/panorama.mjs',import.meta.url));
  const result=spawnSync(process.execPath,[cli,'-'],{input,encoding:'utf8'});
  assert.notEqual(result.status,0);
  assert.equal(result.stdout,'');
  assert.match(result.stderr,/非空白/);
});

test('CLI 文件和标准输入给出相同结果，文件只读，错误输入不输出部分结果',t=>{
  const cli=fileURLToPath(new URL('../benchmarks/panorama.mjs',import.meta.url));
  const run=(arg,input)=>spawnSync(process.execPath,[cli,arg],{input,encoding:'utf8'});
  const dir=mkdtempSync(join(tmpdir(),'panorama-'));
  t.after(()=>rmSync(dir,{recursive:true,force:true}));
  const file=join(dir,'对照.json');
  const cases=[{...fixture(),critical:[]}];
  const json=JSON.stringify(cases);
  writeFileSync(file,json);
  for(const result of [run(file),run('-',json)]){
    assert.equal(result.status,0,result.stderr);
    assert.deepEqual(JSON.parse(result.stdout),metrics(cases));
  }
  assert.equal(readFileSync(file,'utf8'),json);
  const bad=run('-',JSON.stringify([...cases,{...fixture(),groups:null}]));
  assert.notEqual(bad.status,0);
  assert.equal(bad.stdout,'');
  assert.match(bad.stderr,/对照/);
});
