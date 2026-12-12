import { randomUUID } from 'node:crypto';
import { writeFileSync, readFileSync } from 'node:fs';
import { join } from 'node:path';
import { emptyState, projectState, isCurrent } from './events.mjs';
import { createHash } from 'node:crypto';
import { samplePrompt, prepareSample, sampleGroupingPrompt } from './samples.mjs';
import { claimPrompt, buildPrompt, readWork, readProposal, directionOf,
  groupingPrompt, parseGroups, assignGroups } from './ideas.mjs';

export class InputError extends Error {
  constructor(message,status=400){super(message);this.status=status}
}
function validate(input,state,policy){
  if(!input || !['start','feedback','stop'].includes(input.type)) throw new InputError('未知操作');
  if(input.type!=='start' && (!state.project || !isCurrent(state,input)))
    throw new InputError('项目或轮次已经变更，请核对后再发。',409);
  if(input.type==='stop') return;
  if(input.mode!==undefined && !['sample','prototype'].includes(input.mode))throw new InputError('未知交付入口');
  if(typeof input.text!=='string' || !input.text.trim() || input.text.length>policy.maxInput)
    throw new InputError('请输入 1 到 '+policy.maxInput+' 个字符。');
  if(input.type==='feedback'){
    if(input.answerTo!==undefined && (typeof input.answerTo!=='string' || input.answerTo.length>policy.maxInput))
      throw new InputError('无效的宿主追问');
    if(input.refs!==undefined && (!Array.isArray(input.refs) ||
      input.refs.some(ref=>!state.items.some(item=>item.id===ref)) || new Set(input.refs).size!==input.refs.length))
      throw new InputError('找不到引用作品或重复引用');
  }
}
const noteOf=err=>String(err.message).split('\n')[0].slice(0,240);
const since=start=>Math.round(performance.now()-start);

function createRequest(bus,policy,round){
  return async (actor,purpose,prompt,onDelta)=>{
    const {id:by,model,source}=actor;
    const origin={...round.origin,by};
    const started=performance.now();
    const signal=AbortSignal.any([round.signal,AbortSignal.timeout(policy.turnMs)]);
    const info={purpose,model,source};
    signal.throwIfAborted();
    bus.publish('request.started',origin,info);
    let firstMs;
    try{
      const result=await actor.run(prompt,{signal,onDelta:text=>{
        firstMs??=since(started);
        onDelta?.(text);
      }});
      signal.throwIfAborted();
      bus.publish('request.finished',origin,{...info,firstMs,ms:since(started),usage:result.usage,model:result.model});
      return result.text;
    }catch(err){
      bus.publish('request.failed',origin,{...info,firstMs,ms:since(started),cancelled:round.signal.aborted,reason:noteOf(err)});
      throw err;
    }
  };
}

export function createStudio({bus,fleet,probe,dir,policy,onChange=()=>{},previous=[]}){
  let state=emptyState();
  let history=[], active;
  const jobs=new Set();
  const emit=(round,by,type,data)=>bus.publish(type,{...round.origin,by},data);
  function remember(data) {
    const selected=(data.refs??[]).map(id=>state.items.find(i=>i.id===id));
    const turn={question:data.answerTo,text:data.text,selected:selected.map(i=>i.tag+' '+i.title)};
    history=[...history,turn];
  }
  function observe(event) {
    if(event.type==='idea.published') history=[];
    if(event.type==='intent.updated') remember(event.data);
    const next=projectState(state,event);
    if(next!==state){state=next;return true}
    return false;
  }
  for(const event of previous) observe(event);
  bus.subscribe('*',e=>{if(observe(e))onChange(state)});
  if(state.status==='running')
    bus.publish('exploration.stopped',{project:state.project,round:state.round,by:'studio'},{message:'上次运行中断，已保留完成的作品。'});
  function artifact(id) {
    if(!/^[a-f0-9-]+$/.test(id) || !state.items.some(i=>i.id===id && i.sample===undefined))return;
    return join(dir,id+'.html');
  }

  function announce(round,actor,proposal){
    const duplicateOf=[...round.claims].find(([id,p])=>id!==actor.id && directionOf(p)===directionOf(proposal))?.[0];
    round.claims.set(actor.id,proposal);
    emit(round,actor.id,'proposal.declared',{proposal,duplicateOf});
  }

  async function createWork(round,actor,direct) {
    const {signal,context,mode}=round;
    const showing=mode==='sample';
    const {id:by,source}=actor;
    let phase='proposal';
    try{
      let proposal;
      if(!direct){
        const plan=showing?samplePrompt(context,null,[...round.claims.values()],round.reference,true):claimPrompt(context);
        proposal=readProposal(await round.request(actor,'proposal',plan));
        announce(round,actor,proposal);
      }
      const neighbors=[...round.claims].filter(([id])=>id!==by).map(([,p])=>p);
      const prompt=(showing?samplePrompt:buildPrompt)(context,proposal,neighbors,round.reference);
      phase=showing?'sample':'build';
      let partial='';
      const text=await round.request(actor,phase,prompt,chunk=>{
        if(!direct||proposal||signal.aborted)return;
        partial+=chunk;
        if(!partial.includes('\n'))return;
        try{proposal=readProposal(partial.split('\n')[0])}catch{return}
        announce(round,actor,proposal);
      });
      const id=randomUUID();
      const work=showing?prepareSample(text,dir,id,policy):readWork(text);
      if(!proposal || directionOf(proposal)!==directionOf(work.proposal)) announce(round,actor,work.proposal);
      if(showing){
        signal.throwIfAborted();
        round.works.push(work);
        const {title,action:form,result:caption}=work.proposal;
        const item={id,tag:round.origin.round+'-'+round.works.length,source,title,form,caption,
          sample:work.sample,score:work.score,group:assignGroups(round.works)[id],round:round.origin.round};
        emit(round,by,'sample.ready',{item,hash:work.hash,ms:since(round.started)});
        return;
      }
      phase='probe';
      const file=join(dir,id+'.html');
      writeFileSync(file,work.html,{mode:0o600});
      const proof=await probe.inspect(work.html,{signal,beforePath:join(dir,id+'-before.png'),afterPath:join(dir,id+'-after.png')});
      signal.throwIfAborted();
      const candidate={id,proof,proposal:work.proposal,hash:createHash('sha256').update(work.html).digest('hex')};
      round.works.push(candidate);
      const group=assignGroups(round.works)[id];
      const {title,action,result}=work.proposal;
      const tag=round.origin.round+'-'+round.works.length;
      const item={id,tag,source,title,action,result,group,round:round.origin.round};
      emit(round,by,'prototype.ready',{item,proof,hash:candidate.hash,problem:work.proposal.problem,ms:since(round.started)});
    }catch(err){
      if(!signal.aborted) emit(round,by,mode+'.failed',{source,phase,reason:noteOf(err)});
    }
  }

  async function finish(round) {
    const {works,signal}=round;
    if(signal.aborted)return;
    if(works.length>1){
      try {
        const prompt=round.mode==='sample'?sampleGroupingPrompt:groupingPrompt;
        const text=await round.request(fleet.curator,'group',prompt(works,[round.context.idea,...round.context.history.map(t=>t.text)].join(' / ')));
        const semantic=parseGroups(text,works.length);
        if(!signal.aborted) emit(round,'curator',round.mode+'s.grouped',{groups:assignGroups(works,semantic),semantic});
      }catch(err){
        if(!signal.aborted) emit(round,'curator','grouping.failed',{reason:noteOf(err)});
      }
    }
    if(!signal.aborted) emit(round,'studio','round.completed',{
      message:works.length?'':round.mode==='sample'?'这轮没有收到可展示的样品。':'这轮没有可操作的作品。',
      count:works.length,ms:since(round.started)
    });
  }

  function subscribeIntent(handler){
    for(const type of ['idea.published','intent.updated']){
      bus.subscribe(type,event=>{
        const round=active;
        if(!round || !isCurrent(round.origin,event))return;
        round.context={idea:state.idea,history};
        round.tasks.push(handler(round));
      });
    }
  }
  fleet.schools.forEach((actor,index)=>subscribeIntent(round=>createWork(round,actor,index<policy.direct)));

  function stop(message){
    if(!active || state.status!=='running') return;
    active.controller.abort();
    emit(active,'user','exploration.stopped',{message});
  }
  function submit(input){
    validate(input,state,policy);
    if(input.type==='stop'){stop('已停止，可以继续试用现有作品。');return state}
    const first=input.type==='start';
    const origin={project:first?randomUUID():state.project,round:first?1:state.round+1,by:'user'};
    const mode=input.mode??(first?'prototype':state.mode);
    const data={text:input.text.trim(),mode};
    let reference='';
    if(!first) {
      data.refs=input.refs??[];
      if(input.answerTo) data.answerTo=input.answerTo;
      const selected=data.refs.map(id=>state.items.find(i=>i.id===id));
      reference=selected.map(item=>{
        const body=item.sample===undefined?readFileSync(artifact(item.id),'utf8'):
          item.sample+(item.score?'\n拍谱：'+item.score:'');
        return '【'+item.tag+' '+item.title+'】\n'+body;
      }).join('\n');
      bus.publish('feedback.received',{...origin,round:state.round},data);
    }
    stop('收到新方向，已停止上一轮。');
    const controller=new AbortController();
    const round={origin,reference,mode,
      controller,signal:controller.signal,started:performance.now(),tasks:[],works:[],claims:new Map()};
    active=round;
    round.request=createRequest(bus,policy,round);
    bus.publish(first?'idea.published':'intent.updated',origin,data);
    const done=Promise.all(round.tasks).then(()=>finish(round));
    jobs.add(done);
    done.then(()=>jobs.delete(done),()=>jobs.delete(done));
    return state;
  }
  return {submit,state:()=>state,artifact,
    settle:()=>Promise.all([...jobs]),close:async()=>{stop('已关闭。');await Promise.allSettled([...jobs]);await fleet.close()}};
}
