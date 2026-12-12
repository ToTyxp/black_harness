import {mkdirSync} from 'node:fs';
import {settings} from '../experiments/settings.mjs';
import {createStudio} from '../experiments/studio.mjs';
import {createBus} from '../experiments/events.mjs';
import {openFleet} from '../experiments/fleet.mjs';
import {openProbe} from '../experiments/probe.mjs';
import {cases} from './cases.mjs';

const names=process.argv.slice(2);
if(!names.length || !names.every(name=>Object.hasOwn(cases,name))) throw new Error('输入题目名：'+Object.keys(cases).join(', '));
const policy={...settings};
if(process.env.SCHOOLS)policy.schools=process.env.SCHOOLS.split(',');
if(process.env.DIRECT)policy.direct=Number(process.env.DIRECT);
const dir='tmp/study-'+Date.now();
mkdirSync(dir,{recursive:true,mode:0o700});
console.log(dir,policy.schools,'direct',policy.direct);
const bus=createBus(dir+'/events.jsonl');
bus.subscribe('*',e=>{
  if(['idea.published','intent.updated','prototype.ready','prototype.failed','proposal.declared','round.completed','request.failed','prototypes.grouped','grouping.failed'].includes(e.type))
    console.log(e.seq,e.type,e.by,e.data.ms??'',e.data.item?.title??e.data.proposal?.title??e.data.text??e.data.reason??e.data.semantic??'');
});
const start=performance.now();
const fleet=openFleet(policy);
await fleet.ready().catch(async err=>{await fleet.close();throw err});
const probe=await openProbe(policy).catch(async err=>{await fleet.close();throw err});
console.log('boot',Math.round(performance.now()-start));
const lab=createStudio({bus,fleet,probe,dir,policy});
try{
  for(const key of names){
    const [idea,feedback]=cases[key];
    lab.submit({type:'start',text:idea});
    await lab.settle();
    const {project,round,items}=lab.state();
    console.log(key,project,'drafts',items.length);
    if(!items.length) process.exitCode=1;
    if(!process.env.FIRST_ONLY){
      lab.submit({type:'feedback',project,round,refs:items.slice(0,1).map(i=>i.id),text:feedback});
      await lab.settle();
      if(!lab.state().items.some(i=>i.round===2)) process.exitCode=1;
    }
  }
}finally{await lab.close();await probe.close()}
