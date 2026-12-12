// Render a short, deterministic drum pattern as 16-bit mono PCM.
export function rhythmAudio(score,settings) {
  const pattern=score.replace(/[\s|｜]/gu,'');
  if(!pattern || pattern.length>settings.maxBeats || /[^咚哒嗒·]/u.test(pattern) || !/[咚哒嗒]/u.test(pattern))
    throw new Error('节奏样品的拍谱无效');
  const hz=settings.sampleRate;
  const step=Math.round(hz*30/settings.bpm);
  const length=step*pattern.length;
  const bytes=Buffer.alloc(44+2*length);
  bytes.write('RIFF',0);bytes.writeUInt32LE(bytes.length-8,4);
  bytes.write('WAVEfmt ',8);bytes.writeUInt32LE(16,16);
  bytes.writeUInt16LE(1,20);bytes.writeUInt16LE(1,22);
  bytes.writeUInt32LE(hz,24);bytes.writeUInt32LE(hz*2,28);
  bytes.writeUInt16LE(2,32);bytes.writeUInt16LE(16,34);
  bytes.write('data',36);bytes.writeUInt32LE(length*2,40);
  let seed=17,last=0;
  for(let i=0;i<length;i++){
    const beat=pattern[Math.floor(i/step)], n=i%step, t=n/hz, phase=2*Math.PI*t;
    seed=(Math.imul(1664525,seed)+1013904223)>>>0;
    const x=seed/2147483648-1;
    const noise=(x-last)*0.5;last=x;
    let a=0;
    if(beat==='咚')a=Math.sin(phase*53+13*(1-Math.exp(-34*t)))*Math.exp(-12*t);
    if(beat==='哒')a=0.6*noise*Math.exp(-19*t)+0.37*Math.sin(phase*194)*Math.exp(-22*t);
    if(beat==='嗒')a=0.56*noise*Math.exp(-47*t);
    const envelope=Math.min(1,n/(hz*0.002),(step-n)/(hz*0.008));
    bytes.writeInt16LE(Math.round(a*26000*envelope),44+2*i);
  }
  return bytes;
}
