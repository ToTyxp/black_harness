import test from 'node:test';
import assert from 'node:assert/strict';
import {rhythmAudio} from '../experiments/rhythm.mjs';
const audio={sampleRate:24000,bpm:120,maxBeats:32};
test('鼓点按半拍排列，休止位置静音，波形可重复',()=>{
  const a=rhythmAudio('咚 · ｜哒 嗒',audio);
  assert.deepEqual(a,rhythmAudio('咚·哒嗒',audio));
  assert.equal(a.toString('ascii',8,12),'WAVE');
  assert.equal(a.length,44+2*audio.sampleRate);
  const step=audio.sampleRate/2;
  assert.ok(a.subarray(44,44+step).some(Boolean));
  assert.ok(!a.subarray(44+step,44+2*step).some(Boolean));
  for(const bad of ['','··','咚X','咚'.repeat(audio.maxBeats+1)])assert.throws(()=>rhythmAudio(bad,audio));
});
