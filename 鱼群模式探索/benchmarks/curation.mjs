import {readFileSync,appendFileSync,mkdirSync} from 'node:fs';
import {startWorker} from '../experiments/providers.mjs';
import {settings} from '../experiments/settings.mjs';
import {groupingPrompt,parseGroups} from '../experiments/ideas.mjs';

const fixtures=JSON.parse(readFileSync(new URL('./curation-fixtures.json',import.meta.url)));
mkdirSync('tmp',{recursive:true});
const output='tmp/curation-'+Date.now()+'.jsonl';
console.log(output);
const worker=await startWorker(settings.curator,settings.models[settings.curator],settings);
try{
  for(const [ix,{intent,works}] of fixtures.entries()){
    const row={ix};
    const start=performance.now();
    try{
      const result=await worker.run(groupingPrompt(works,intent),{signal:AbortSignal.timeout(settings.turnMs)});
      row.tokens=result.usage?.totalTokens;
      row.groups=parseGroups(result.text,works.length);
    }catch(err){row.error=err.message.slice(0,150)}
    row.ms=Math.round(performance.now()-start);
    appendFileSync(output,JSON.stringify(row)+'\n');
    console.log(row);
  }
}finally{await worker.close()}
