import {spawnSync} from 'node:child_process';
import {settings} from '../experiments/settings.mjs';

const widths=process.argv.slice(2).map(Number);
if(!widths.length || !widths.every(n=>Number.isInteger(n)&&n>0))
  throw new Error('请按顺序给出需要测量的鱼群数量');
for(const count of widths){
  const schools=Array.from({length:count},(_,i)=>settings.schools[i%settings.schools.length]);
  const result=spawnSync(process.execPath,['benchmarks/study.mjs','swarm','reading'],{
    env:{...process.env,FIRST_ONLY:'1',SCHOOLS:schools.join(',')},stdio:'inherit'});
  if(result.status!==0){process.exitCode=1;break}
}
