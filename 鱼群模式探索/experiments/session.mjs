import {publishReceipt,roundView} from './receipt.mjs';
import {join} from 'node:path';
import {createBus,readEvents} from './events.mjs';
import {createStudio,InputError} from './studio.mjs';
import {serveArtifacts} from './artifacts.mjs';

// A project keeps one set of workers. Reopening old links costs no model request.
export async function createSession({dir,session,policy,openFleet,openProbe}){
  const file=join(dir,'events.jsonl');
  const previous=readEvents(file);
  const bus=createBus(file);
  let init,probe,lab;
  let cursor=previous.length;
  const failures=[];
  const service=await serveArtifacts(id=>lab?.artifact(id));
  const actor=(source,index)=>({
    id:index===null?'curator':'fish-'+(index+1),source,model:policy.models[source].model,
    async run(text,options){
      const fleet=await init;
      options.signal.throwIfAborted();
      return (index===null?fleet.curator:fleet.schools[index]).run(text,options);
    }
  });
  const fleet={
    schools:policy.schools.map(actor),
    curator:actor(policy.curator,null),
    async close(){await (await init?.catch(()=>null))?.close()}
  };
  function warm(){
    if(!init) {
      init=(async()=>{
        const [a,b]=await Promise.allSettled([openFleet(policy),openProbe(policy)]);
        if(b.status==='fulfilled')probe=b.value;
        if(a.status==='rejected')throw a.reason;
        if(b.status==='rejected'){await a.value.close();throw b.reason}
        return a.value;
      })();
      init.catch(err=>failures.push({phase:'startup',reason:err.message}));
    }
  }
  const emit=state=>{
    cursor++;
    publishReceipt(dir,snapshot(state));
  };
  bus.subscribe('prototype.failed',e=>failures.push({round:e.round,source:e.data.source,phase:e.data.phase,reason:e.data.reason}));
  lab=createStudio({dir,bus,previous,fleet,policy,onChange:emit,probe:{inspect:(...args)=>probe.inspect(...args)}});

  publishReceipt(dir,snapshot(lab.state()));
  function snapshot(state){
    const tags=new Map(state.items.map(item=>[item.id,item.tag]));
    return {session,cursor,round:state.round,status:state.status,message:state.message,
      failures,
      items:state.items.map(i=>({
        round:i.round,tag:i.tag,title:i.title,action:i.action,result:i.result,source:i.source,group:tags.get(i.group),
        url:service.url(i.id),preview:join(dir,i.id+'-after.png'),initial:join(dir,i.id+'-before.png')
      }))};
  }
  function status(){return roundView(snapshot(lab.state()))}
  async function command({op,round,text,refs,answerTo}){
    if(op==='status')return status();
    if(op==='warm'){
      warm();await init;return status();
    }
    const state=lab.state();
    if(op==='start' && !state.project){
      warm();
      lab.submit({type:'start',text});
    }else if(op==='feedback'){
      if(!Array.isArray(refs))throw new InputError('引用须为作品编号列表');
      const ids=refs.map(tag=>{
        const item=state.items.find(i=>i.tag===tag);
        if(!item)throw new InputError('作品编号不存在：'+tag);
        return item.id;
      });
      warm();
      lab.submit({type:'feedback',project:state.project,round,text,refs:ids,answerTo});
    }else if(op==='stop'){
      lab.submit({type:'stop',project:state.project,round});
    }else throw new InputError('当前会话不支持该操作');
    return status();
  }
  async function close(){
    await lab.close();
    await Promise.all([service.close(),probe?.close()]);
    publishReceipt(dir,{...snapshot(lab.state()),status:'closed',items:[],message:'会话已关闭，请使用 reopen 重新获取链接。'});
  }
  return {command,close};
}
