import { randomUUID } from 'node:crypto';
import { writeFileSync, readFileSync } from 'node:fs';
import { join } from 'node:path';
import { emptyState, projectState, isCurrent } from './events.mjs';
import { digest } from './probe.mjs';
import { askPrompt, claimPrompt, buildPrompt, readWork, readProposal, directionOf,
  groupingPrompt, parseGroups, assignGroups } from './ideas.mjs';

export class InputError extends Error {
  constructor(message,status=400){super(message);this.status=status}
}
function validate(input,state,policy){
  if(!input || !['start','feedback','stop'].includes(input.type)) throw new InputError('未知操作');
  if(input.type!=='start' && (!state.project || !isCurrent(state,input)))
    throw new InputError('项目或轮次已经变更，请核对后再发。',409);
  if(input.type==='stop') return;
  if(typeof input.text!=='string' || !input.text.trim() || input.text.length>policy.maxInput)
    throw new InputError('请输入 1 到 '+policy.maxInput+' 个字符。');
  if(input.type==='feedback'){
    if(input.id!==undefined && !state.items.some(i=>i.id===input.id)) throw new InputError('找不到引用作品');
    if(input.point!==undefined && (!input.id || !input.point ||
        ![input.point.x,input.point.y].every(v=>Number.isFinite(v)&&v>=0&&v<=1))) throw new InputError('标记位置无效');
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

export function createStudio({bus,fleet,probe,dir,policy,onChange=()=>{}}){
  let state=emptyState(policy.examples);
  let history=[], active;
  const jobs=new Set();
  const allFiles=new Map();
  const emit=(round,by,type,data)=>bus.publish(type,{...round.origin,by},data);
  bus.subscribe('*',e=>{
    const next=projectState(state,e);
    if(next!==state){state=next;onChange(state)}
  });

  async function question(round){
    try{
      const text=(await round.request(fleet.guide,'question',askPrompt(round.context))).trim();
      if(!text) throw new Error('追问为空');
      if(!round.signal.aborted) emit(round,'guide','question.asked',{text});
    }catch(err){
      if(!round.signal.aborted) emit(round,'guide','question.failed',{reason:noteOf(err)});
    }
  }

  function announce(round,actor,proposal){
    const duplicateOf=[...round.claims].find(([id,p])=>id!==actor.id && directionOf(p)===directionOf(proposal))?.[0];
    round.claims.set(actor.id,proposal);
    emit(round,actor.id,'proposal.declared',{proposal,duplicateOf});
  }

  async function createWork(round,actor,direct) {
    const {signal,context}=round;
    const {id:by,source}=actor;
    let phase='proposal';
    try{
      let proposal;
      if(!direct){
        proposal=readProposal(await round.request(actor,'proposal',claimPrompt(context)));
        announce(round,actor,proposal);
      }
      const neighbors=[...round.claims].filter(([id])=>id!==by).map(([,p])=>p);
      const prompt=buildPrompt(context,proposal,neighbors,round.reference);
      phase='build';
      let partial='';
      const text=await round.request(actor,'build',prompt,chunk=>{
        if(!direct||proposal||signal.aborted)return;
        partial+=chunk;
        if(!partial.includes('\n'))return;
        try{proposal=readProposal(partial.split('\n')[0])}catch{return}
        announce(round,actor,proposal);
      });
      const work=readWork(text);
      if(!proposal || directionOf(proposal)!==directionOf(work.proposal)) announce(round,actor,work.proposal);
      phase='probe';
      const id=randomUUID(), file=join(dir,id+'.html');
      writeFileSync(file,work.html,{mode:0o600});
      const proof=await probe.inspect(work.html,{signal,beforePath:join(dir,id+'-before.png'),afterPath:join(dir,id+'-after.png')});
      signal.throwIfAborted();
      const candidate={id,proof,proposal:work.proposal,hash:digest(work.html)};
      round.works.push(candidate);
      allFiles.set(id,file);
      const group=assignGroups(round.works)[id];
      const {title,action,result}=work.proposal;
      const item={id,source,title,action,result,group,round:round.origin.round,url:'/p/'+id};
      emit(round,by,'prototype.ready',{item,proof,hash:candidate.hash,problem:work.proposal.problem,ms:since(round.started)});
    }catch(err){
      if(!signal.aborted) emit(round,by,'prototype.failed',{source,phase,reason:noteOf(err)});
    }
  }

  async function finish(round) {
    const {works,signal}=round;
    if(signal.aborted)return;
    if(works.length>1){
      try {
        const text=await round.request(fleet.guide,'group',groupingPrompt(works));
        const semantic=parseGroups(text,works.length);
        if(!signal.aborted) emit(round,'guide','prototypes.grouped',{groups:assignGroups(works,semantic),semantic});
      }catch(err){
        if(!signal.aborted) emit(round,'guide','grouping.failed',{reason:noteOf(err)});
      }
    }
    if(!signal.aborted) emit(round,'studio','round.completed',{
      message:works.length?'':'这轮没有可操作的作品。可以补一句想法，换个方向再试。',
      count:works.length,ms:since(round.started)
    });
  }

  function subscribeIntent(handler){
    for(const type of ['idea.published','intent.updated']){
      bus.subscribe(type,event=>{
        const round=active;
        if(!round || !isCurrent(round.origin,event))return;
        round.tasks.push(handler(round));
      });
    }
  }
  subscribeIntent(question);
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
    const data={text:input.text.trim()};
    if(first) history=[];
    else {
      if(input.id) data.id=input.id;
      if(input.point) data.point={x:input.point.x,y:input.point.y};
      const old=state.items.find(i=>i.id===data.id);
      const turn={question:state.question,text:data.text,selected:old?.title,point:data.point};
      history=[...history,turn];
      bus.publish('feedback.received',{...origin,round:state.round},data);
    }
    const reference=data.id?readFileSync(allFiles.get(data.id),'utf8'):null;
    stop('收到新方向，已停止上一轮。');
    const controller=new AbortController();
    const round={origin,context:{idea:first?data.text:state.idea,history},reference,
      controller,signal:controller.signal,started:performance.now(),tasks:[],works:[],claims:new Map()};
    active=round;
    round.request=createRequest(bus,policy,round);
    bus.publish(first?'idea.published':'intent.updated',origin,data);
    const done=Promise.all(round.tasks).then(()=>finish(round));
    jobs.add(done);
    done.then(()=>jobs.delete(done),()=>jobs.delete(done));
    return state;
  }
  return {submit,state:()=>state,artifact:id=>allFiles.get(id),
    settle:()=>Promise.all([...jobs]),close:async()=>{stop('已关闭。');await Promise.allSettled([...jobs]);await fleet.close()}};
}
