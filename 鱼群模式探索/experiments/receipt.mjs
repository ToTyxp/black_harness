import {readFileSync,renameSync,watchFile,unwatchFile,writeFileSync} from 'node:fs';
import {join} from 'node:path';
import {settings} from './settings.mjs';

const name='delivery.json';
export function publishReceipt(dir,value){
  const temp=join(dir,name+'.tmp');
  writeFileSync(temp,JSON.stringify(value),{mode:0o600});
  renameSync(temp,join(dir,name));
}

export function roundView(snapshot,round=snapshot.round){
  if(!Number.isInteger(round)||round<0||round>snapshot.round)throw new Error('轮次不存在');
  return {...snapshot,viewing:round,items:snapshot.items.filter(i=>i.round===round),
    failures:snapshot.failures.filter(f=>!f.round||f.round===round)};
}
export function readReceipt(dir,round){
  const snapshot=JSON.parse(readFileSync(join(dir,name),'utf8'));
  return roundView(snapshot,round);
}
export function waitReceipt(dir,after){
  if(!Number.isSafeInteger(after)||after<0)throw new Error('无效的事件位置');
  return new Promise((resolve,reject)=>{
    const path=join(dir,name);
    const changed=()=>inspect(false);
    watchFile(path,{interval:settings.receiptPollMs},changed);
    const timer=setTimeout(()=>inspect(true),settings.eventWaitMs);
    function finish(error,state){
      clearTimeout(timer);
      unwatchFile(path,changed);
      if(error)reject(error);
      else resolve(state);
    }
    function inspect(expired){
      try{
        const state=readReceipt(dir);
        if(after>state.cursor)throw new Error('无效的事件位置');
        if(expired||after<state.cursor||state.status!=='running')finish(null,state);
      }catch(err){finish(err)}
    }
    inspect(false);
  });
}
