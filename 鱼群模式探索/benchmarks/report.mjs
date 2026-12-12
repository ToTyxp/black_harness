import {emptyState,projectState,readEvents} from '../experiments/events.mjs';
import {cases} from './cases.mjs';
import {fileURLToPath} from 'node:url';
import {resolve,join} from 'node:path';

function isTerminal(event){
  return event.type==='round.completed'||event.type==='exploration.stopped';
}
function isProductionFailure(mode,event){
  return mode==='sample' ? event.data.phase==='sample' : ['build','probe'].includes(event.data.phase);
}

export function metrics(events){
  const topics=new Map();
  for(const evt of events.filter(e=>e.type==='idea.published')){
    topics.set(evt.project,Object.keys(cases).find(k=>cases[k][0]===evt.data.text)??'custom');
  }
  const rows=[],projects=new Map();
  for(const group of Map.groupBy(events,e=>e.project+'@'+e.round).values()){
    // Closing a round freezes its deliverables. Model receipts can still arrive later.
    const end=group.findIndex(isTerminal);
    const visible=end<0?group:group.slice(0,end+1);
    const of=type=>visible.filter(e=>e.type===type);
    const start=group.find(e=>e.type==='idea.published' || e.type==='intent.updated');
    if(!start)continue;
    const {project,round}=start;
    const state=projectState(projects.get(project)??emptyState(),start);
    projects.set(project,state);
    const {mode}=state;
    const ready=of(mode+'.ready'),failed=of(mode+'.failed');
    const merged=of(mode+'s.grouped').at(-1)?.data.groups;
    const seen=new Set();
    const arrivals=[];
    for(const {data:{item,ms}} of ready){
      const id=merged?.[item.id]??item.group??item.id;
      if(!seen.has(id))arrivals.push(ms);
      seen.add(id);
    }
    const started=of('request.started');
    const purpose=mode==='sample'?'sample':'build';
    const built=started.filter(e=>e.data.purpose===purpose).length;
    const completed=of('round.completed')[0];
    const stopped=of('exploration.stopped').length>0;
    const phaseFailures=failed.filter(e=>isProductionFailure(mode,e));
    const stoppedBuilds=stopped ? built-ready.length-phaseFailures.length : 0;
    const asked=of('question.asked')[0];
    const usage={};
    for(const [source,requests] of Map.groupBy(started,e=>e.data.source)){
      const timed=group.filter(e=>e.type==='request.finished'&&e.data.source===source);
      const tokens=timed.map(e=>e.data.usage?.totalTokens).filter(Number.isFinite);
      usage[source]={requests:requests.length,completed:timed.length,receipts:tokens.length,
        tokens:tokens.length?tokens.reduce((sum,a)=>sum+a,0):null};
    }
    rows.push({topic:topics.get(project),round,mode,
      asked:asked?asked.at-start.at:null,first:arrivals[0]??null,third:arrivals[2]??null,
      complete:completed?.data.ms??null,builds:built,ready:ready.length,groups:seen.size,
      failed:failed.length,stoppedBuilds,assessedBuilds:built-stoppedBuilds,
      cancelledRequests:group.filter(e=>e.type==='request.failed'&&e.data.cancelled).length,
      grouped:!!merged,usage});
  }
  return rows;
}
if(process.argv[1] && resolve(process.argv[1])===fileURLToPath(import.meta.url)){
  for(const dir of process.argv.slice(2)){
    const rows=metrics(readEvents(join(dir,'events.jsonl')));
    console.log(JSON.stringify({dir,rows},null,2));
  }
}
