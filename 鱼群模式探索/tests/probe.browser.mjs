import test from 'node:test';
import assert from 'node:assert/strict';
import { openProbe } from '../experiments/probe.mjs';
import { settings } from '../experiments/settings.mjs';

test('真实浏览器从外部执行第一次操作', async t=>{
  const probe=await openProbe(settings);
  t.after(()=>probe.close());
  const ok='<button data-try onclick="this.textContent=\'第一条证据\'">查看证据</button>';
  const result=await probe.inspect(ok);
  assert.equal(result.before.text,'查看证据');
  assert.equal(result.after.text,'第一条证据');
  await assert.rejects(probe.inspect('<button data-try>不能操作</button>'),/没有可观测/);
  await assert.rejects(probe.inspect('<button hidden data-try>隐藏</button>'),/可见/);
  await assert.rejects(probe.inspect(ok+'<script>oops()</script>'),/ReferenceError/);
  await assert.rejects(probe.inspect('<iframe/>'),/嵌套/);
  await assert.rejects(probe.inspect(ok+'<script>localStorage.setItem("key","test")</script>'),/SecurityError/);
  await assert.rejects(probe.inspect(ok,{signal:AbortSignal.abort()}),{name:'AbortError'});
});
