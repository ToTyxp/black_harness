import {mkdirSync,writeFileSync,appendFileSync} from 'node:fs';
import {startWorker} from '../experiments/providers.mjs';
import {openProbe} from '../experiments/probe.mjs';
import {buildPrompt,readWork} from '../experiments/ideas.mjs';
import {settings} from '../experiments/settings.mjs';
import {cases} from './cases.mjs';

const dir='tmp/first-'+Date.now();
mkdirSync(dir,{recursive:true,mode:0o700});
const source=settings.schools[0];
const actor=await startWorker(source,settings.models[source],settings);
const probe=await openProbe(settings).catch(async e=>{await actor.close();throw e});
console.log(dir);
try{
  for(const [ix,name] of ['memory','swarm','reading','study','project'].entries()){
    const idea=cases[name][0];
    const base=buildPrompt({idea,history:[]},null,[],null);
    for(const budget of ix%2?[900,1800]:[1800,900]){
      const prompt=base.replace(/尽量控制在\d+字符/,'尽量控制在'+budget+'字符');
      const row={name,budget};
      const start=performance.now();
      const elapsed=()=>Math.round(performance.now()-start);
      try{
        const answer=await actor.run(prompt,{onDelta:()=>{row.first??=elapsed()},signal:AbortSignal.timeout(settings.turnMs)});
        row.modelMs=elapsed();row.tokens=answer.usage?.totalTokens;
        const {proposal,html}=readWork(answer.text);
        row.proposal=proposal;row.chars=html.length;
        const path=dir+'/'+name+'-'+budget;
        writeFileSync(path+'.html',html);
        const proof=await probe.inspect(html,{beforePath:path+'-before.png',afterPath:path+'-after.png'});
        row.ms=elapsed();row.probe=proof.elapsedMs;
        row.before=proof.before.text;row.after=proof.after.text;
      }catch(err){row.error=err.message}
      appendFileSync(dir+'/scores.jsonl',JSON.stringify(row)+'\n');
      console.log(name,budget,row.ms,row.chars,row.error??row.proposal?.title);
    }
  }
}finally{await Promise.all([actor.close(),probe.close()])}
