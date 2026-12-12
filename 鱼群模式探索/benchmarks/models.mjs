import { mkdirSync, writeFileSync, appendFileSync } from 'node:fs';
import { join } from 'node:path';
import { providers, startWorker } from '../experiments/providers.mjs';
import { settings } from '../experiments/settings.mjs';
import { openProbe } from '../experiments/probe.mjs';

const prompt='只返回一份可直接运行的中文单页 HTML。做一个论文阅读工具：预置两条具体、有冲突的研究结论，点击带 data-try 属性的按钮展开两种证据，再点收起。排版精美，内联 CSS 和 JS，无外链，限 900 个字符。直接以 <!doctype html> 开头，到 </html> 为止，不调用工具，不写解释。';
const out=join('tmp','models-'+Date.now());
mkdirSync(out,{recursive:true,mode:0o700});
console.log(out);
const probe=await openProbe(settings);
const sources=process.argv.slice(2);
const now=()=>Math.round(performance.now());
async function sample(source, config, stage, count) {
  const {model}=config;
  let worker;
  const boot=now();
  const records=[];
  const save=row=>{
    records.push(row);
    appendFileSync(join(out,'samples.jsonl'), JSON.stringify(row)+'\n');
    console.log(source,model,stage,row.run,row.ms,row.error??'✓');
  };
  try {
    worker=await startWorker(source,config,settings);
    const bootMs=now()-boot;
    for(let run=1;run<=count;run++) {
      const row={source,...config,stage,run,bootMs};
      const start=now();
      try {
        const reply=await worker.run(prompt,{
          signal:AbortSignal.timeout(settings.turnMs),
          onDelta:()=>{row.firstMs??=now()-start}
        });
        row.generationMs=now()-start;
        row.usage=reply.usage;
        row.returned=reply.model;
        const html=reply.text.replace(/^```(?:html)?\s*|\s*```$/gi,'').trim();
        if(!/^[a-z0-9.-]+$/i.test(model)) throw new Error('无效模型标识');
        const name=join(out, model+'-'+stage+'-'+run);
        writeFileSync(name+'.html',html);
        const result=await probe.inspect(html,{afterPath:name+'.png'});
        row.probeMs=result.elapsedMs;
        row.ms=now()-start;
        row.bytes=Buffer.byteLength(html);
      } catch(err) {row.error=err.message.slice(0,160); row.elapsedMs=now()-start}
      save(row);
      if(worker.closed) break;
    }
  } catch(err) {save({source,...config,stage,run:0,error:err.message.slice(0,160)})}
  finally {await worker?.close()}
  return records;
}
async function measure(source){
  const models=await providers[source].list({closeGraceMs:settings.closeGraceMs});
  const first=[];
  for(const option of models) {
    const [r]=await sample(source,option,'screen',1);
    if(r.ms) first.push({option,ms:r.ms});
  }
  const finalists=first.sort((a,b)=>a.ms-b.ms).slice(0,2);
  const comparison=[];
  for(const {option,ms} of finalists) {
    const extra=await sample(source,option,'final',2);
    if(extra.length!==2||!extra.every(r=>r.ms)) continue;
    const times=[ms,...extra.map(r=>r.ms)].sort((a,b)=>a-b);
    comparison.push({...option,times,medianMs:times[1]});
  }
  const ranked=comparison.sort((a,b)=>a.medianMs-b.medianMs);
  writeFileSync(join(out,source+'.json'),JSON.stringify(ranked,null,2)+'\n');
  console.log(source,ranked);
  if(!ranked.length) throw new Error(source+' 没有通过复测的候选');
}
try{
  const results=await Promise.allSettled((sources.length?sources:Object.keys(providers)).map(measure));
  for(const result of results) if(result.status==='rejected'){console.error(result.reason);process.exitCode=1}
}finally{await probe.close()}
