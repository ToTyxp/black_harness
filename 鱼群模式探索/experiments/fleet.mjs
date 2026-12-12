import {startWorker} from './providers.mjs';

export async function openFleet(policy) {
  const lineup=[policy.curator,...policy.schools];
  const tasks=await Promise.allSettled(lineup.map(source=>startWorker(source,policy.models[source],policy)));
  const actors=tasks.map((result,index)=>{
    const source=lineup[index], model=policy.models[source].model;
    const id=index?'fish-'+index:'curator';
    if (result.status==='rejected') return {source,model,id,error:result.reason.message};
    const worker=result.value;
    let pending=Promise.resolve();
    function run(prompt,{signal,onDelta}){
      const request=pending.then(()=>{
        signal.throwIfAborted();
        return worker.run(prompt,{signal,onDelta});
      });
      pending=request.catch(()=>{});
      return request;
    }
    return {source,model,id,run,close:async()=>{await pending;await worker.close()}};
  });
  const close=()=>Promise.allSettled(actors.filter(w=>w.close).map(w=>w.close()));
  const failures=actors.filter(w=>w.error);
  if(failures.length) {
    await close();
    throw new Error('热池未就绪：'+failures.map(w=>w.id+' '+w.source+' '+w.error).join(' / '));
  }
  return {curator:actors[0],schools:actors.slice(1),close};
}
