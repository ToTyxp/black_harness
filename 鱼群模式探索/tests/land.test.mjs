import test from 'node:test';
import assert from 'node:assert/strict';
import {validateUnit} from '../scripts/land.mjs';

test('只允许鱼群开发分支的具体文件',()=>{
  const input=['codex/swarm-idea-lab','鱼群模式探索/','feat(swarm):试用原型'];
  validateUnit(...input,['experiments/events.mjs','README.md','.agents/notes/README.md']);
  validateUnit(...input,['.agents/skills/swarm-ideas/SKILL.md','.agents/skills/swarm-ideas/agents/openai.yaml']);
  for(const path of ['.agents/skills/other/SKILL.md','.agents/skills/swarm-ideas/code.sh','.agents/skills/swarm-ideas/agents/other.yaml'])
    assert.throws(()=>validateUnit(...input,[path]));
  for(const path of ['../README.md','../assembly/a','tests/../../.ssh/config','experiments','docs/*','tmp/log','/docs/a','docs/:/oops','docs/.git/c']){
    assert.throws(()=>validateUnit(...input,[path]));
  }
  for(const branch of ['main','codex/other','codex/swarm-a/b'])
    assert.throws(()=>validateUnit(branch,...input.slice(1),['README.md']));
  assert.throws(()=>validateUnit(input[0],'',input[2],['README.md']));
  assert.throws(()=>validateUnit(...input,[]));
  assert.throws(()=>validateUnit(...input,['docs/iterations']));
});
