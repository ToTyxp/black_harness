import test from 'node:test';
import assert from 'node:assert/strict';
import { openFleet } from '../experiments/fleet.mjs';
import { settings } from '../experiments/settings.mjs';

const policy={...settings,curator:'agy',schools:['codex','agy']};
test('慢连接不阻塞其他创作者，拒绝时只影响自己的交付',async()=>{
  const slow=Promise.withResolvers(),seen=[];
  const start=async source=>source==='codex'?slow.promise:{
    run:async text=>{seen.push(text);return {text}},
    close:async()=>seen.push('close')
  };
  const fleet=openFleet(policy,start);
  const opts={signal:new AbortController().signal};
  const delayed=fleet.schools[0].run('慢',opts);
  assert.deepEqual(await fleet.schools[1].run('快',opts),{text:'快'});
  slow.reject(new Error('不可用'));
  await assert.rejects(delayed,/codex 启动失败/);
  await assert.rejects(fleet.ready(),/不可用/);
  await fleet.close();
  assert.deepEqual(seen,['快','close','close']);
});
test('连接前已经取消的请求不进入模型，后续需求可继续',async()=>{
  const boot=Promise.withResolvers(),seen=[];
  const fleet=openFleet(policy,async()=>boot.promise);
  const ctrl=new AbortController();
  const old=fleet.schools[0].run('过期',{signal:ctrl.signal});
  ctrl.abort();
  boot.resolve({run:async prompt=>{seen.push(prompt)},close:async()=>{}});
  await assert.rejects(old,{name:'AbortError'});
  await fleet.schools[0].run('新稿',{signal:new AbortController().signal});
  await fleet.close();
  assert.deepEqual(seen,['新稿']);
});
