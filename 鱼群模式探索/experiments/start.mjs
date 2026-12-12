import { mkdirSync } from 'node:fs';
import { settings } from './settings.mjs';
import { createBus } from './events.mjs';
import { openProbe } from './probe.mjs';
import { openFleet } from './fleet.mjs';
import { createStudio } from './studio.mjs';
import { listen } from './http.mjs';

const dir='tmp/live-'+Date.now();
mkdirSync(dir,{recursive:true,mode:0o700});
const policy=settings;
const bus=createBus(dir+'/events.jsonl');
console.log('启动本地鱼群…',dir);
const fleet=await openFleet(policy);
const probe=await openProbe(policy).catch(async err=>{await fleet.close();throw err});
const service=await listen({
  policy,
  create:onChange=>createStudio({bus,fleet,probe,dir,policy,onChange})
}).catch(async err=>{await probe.close();throw err});
console.log('鱼群已就绪',service.origin);
let closing=false;
async function stop(){
  if(closing)return;
  closing=true;
  await service.close();
  await probe.close();
}
process.on('SIGINT',stop);
process.on('SIGTERM',stop);
