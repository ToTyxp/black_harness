import test from 'node:test';
import assert from 'node:assert/strict';
import { readWork, readProposal, buildPrompt, parseGroups, assignGroups, directionOf } from '../experiments/ideas.mjs';

test('同义不由字符串规则擅自决定，规范化的完全相同声明可命中',()=>{
  const a=readProposal('对照｜冲突｜点一下！｜证据');
  const b=readProposal('展开|另一题|点一下|证 据');
  assert.equal(directionOf(a),directionOf(b));
  const input={idea:'原始想法',history:[{text:'改口'}]};
  const prompt=buildPrompt(input,b,[a],'旧页面');
  for(const word of ['原始想法','改口','对照','展开','旧页面']) assert.ok(prompt.includes(word));
  assert.ok(prompt.includes(JSON.stringify([a])));
  assert.ok(!buildPrompt(input,b,[],'旧页面').includes(JSON.stringify([a])));
  assert.match(prompt,/撞题/);
  assert.throws(()=>readProposal('仅有标题'));
});
test('从完整制品中读取真实声明',()=>{
  assert.throws(()=>readWork('图|读不完|缩放|关系\n<html>'));
  const work=readWork('图|读不完|缩放|关系\n```html\n<html></html>\n```');
  assert.equal(work.html,'<html></html>');
  assert.equal(work.proposal.action,'缩放');
});
test('语义归组需要不重叠的有效下标，机械完全重复不能被拆散',()=>{
  const works=['a','b','c','d'].map(id=>({id,hash:id,proof:{before:{screen:id},after:{screen:id}}}));
  works[2].hash='a';
  works[3].proof=works[1].proof;
  assert.deepEqual(assignGroups(works),{a:'a',b:'b',c:'a',d:'b'});
  assert.deepEqual(assignGroups(works,parseGroups('[[1,2]]',4)),{a:'a',b:'a',c:'a',d:'a'});
  for(const bad of ['[[0,0]]','[[0,1],[1,2]]','[[3,5]]','[1]','{}']) assert.throws(()=>parseGroups(bad,4));
});
