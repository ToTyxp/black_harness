import {startWorker} from './providers.mjs';

// Each subscriber waits only for its own provider. No cross-provider startup barrier.
export function openFleet(policy,start=startWorker) {
  const lineup=[policy.curator,...policy.schools];
  const actors=lineup.map((source,index)=>{
    const id=index?'fish-'+index:'curator';
    const model=policy.models[source].model;
    const boot=start(source,policy.models[source],policy)
      .then(worker=>({worker}),error=>({error}));
    let pending=Promise.resolve();
    async function ready(){
      const {worker,error}=await boot;
      if(error)throw new Error(id+' '+source+' 启动失败：'+error.message);
      return worker;
    }
    function run(prompt,{signal,onDelta}){
      const request=pending.then(async()=>{
        const worker=await ready();
        signal.throwIfAborted();
        return worker.run(prompt,{signal,onDelta});
      });
      pending=request.catch(()=>{});
      return request;
    }
    return {source,model,id,run,ready,close:async()=>{await pending;await (await boot).worker?.close()}};
  });
  return {
    curator:actors[0],schools:actors.slice(1),
    ready:async()=>{await Promise.all(actors.map(actor=>actor.ready()))},
    close:()=>Promise.allSettled(actors.map(actor=>actor.close()))
  };
}
