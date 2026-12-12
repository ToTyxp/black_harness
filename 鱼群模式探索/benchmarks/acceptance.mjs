import { randomBytes } from 'node:crypto';
import { appendFileSync,mkdirSync,writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { chromium } from 'playwright-core';
import { pathFor,serveControl,query } from '../experiments/control.mjs';
import { createSession } from '../experiments/session.mjs';
import { openFleet } from '../experiments/fleet.mjs';
import { openProbe } from '../experiments/probe.mjs';
import { waitReceipt } from '../experiments/receipt.mjs';
import { readEvents } from '../experiments/events.mjs';
import { settings } from '../experiments/settings.mjs';
import { metrics } from './report.mjs';
import { cases } from './cases.mjs';

const portfolio={
  ...cases,
  travel:['我想把旅行照片做成能送给朋友的东西。','别做普通相册。我想让对方猜地点，猜错再给线索。'],
  music:['我想做个练钢琴时知道自己进步没有的小东西。','我只关心同一段连续三次练习里，哪些地方总是出错。']
};
const warm=process.argv.includes('--warm');
const policy={...settings};
if(process.env.SCHOOLS)policy.schools=process.env.SCHOOLS.split(',');
if(process.env.DIRECT)policy.direct=Number(process.env.DIRECT);
const names=process.argv.slice(2).filter(arg=>arg!=='--warm');
if(!names.length || !names.every(name=>Object.hasOwn(portfolio,name)))throw new Error('请输入可用验收题：'+Object.keys(portfolio).join(', '));
const out='tmp/accept-'+Date.now();
mkdirSync(out,{mode:0o700,recursive:true});
console.log(out);
const browser=await chromium.launch({channel:settings.chrome,headless:true,chromiumSandbox:true});

async function showFirst(page,item,elapsed,row) {
  await page.goto(item.url,{waitUntil:'load'});
  const action=page.locator('[data-try]').first();
  await action.waitFor({state:'visible'});
  row.visibleMs=elapsed();
  const before=await page.locator('body').innerText();
  await action.click();
  await page.waitForFunction(text=>document.body.innerText!==text,before);
  row.clickedMs=elapsed();
  row.displayed=item.tag;
  await page.screenshot({path:join(out,row.topic+'-'+row.round+'.png')});
}
async function run(name){
  const session=randomBytes(6).toString('hex'),dir=pathFor(session);
  mkdirSync(dir,{mode:0o700,recursive:true});
  const page=await browser.newPage({viewport:settings.viewport});
  page.setDefaultTimeout(settings.probeMs);
  const started=performance.now();
  const server=await serveControl(session,()=>createSession({dir,session,policy,openFleet,openProbe}));
  const initMs=Math.round(performance.now()-started);
  console.log(name,session);
  try{
    let current;
    const warming=performance.now();
    if(warm)await query(session,{op:'warm'});
    const warmMs=warm?Math.round(performance.now()-warming):0;
    const topics=(warm||process.env.FIRST_ONLY)?portfolio[name].slice(0,1):portfolio[name];
    for(const [index,text] of topics.entries()){
      const row={topic:name,round:index+1,session,initMs,warmMs,schools:policy.schools,direct:policy.direct};
      const cmd=index===0?{op:'start',text}:{op:'feedback',round:1,text,refs:current.items.slice(0,1).map(i=>i.tag)};
      const t=performance.now();
      const elapsed=()=>Math.round(performance.now()-t);
      current=await query(session,cmd);
      let first=false;
      while(true) {
        if(!first && current.items.length) {
          first=true;
          row.receiptMs=elapsed();
          try{await showFirst(page,current.items[0],elapsed,row)}
          catch(err){row.displayError=err.message.slice(0,180)}
          console.log('first',name,row.round,row.receiptMs,row.visibleMs,row.clickedMs,row.displayError??current.items[0].title);
        }
        if(current.status!=='running')break;
        current=await waitReceipt(dir,current.cursor);
      }
      const ledger=metrics(readEvents(join(dir,'events.jsonl'))).at(-1);
      row.ledger=ledger;
      row.representatives=current.items.filter(i=>i.tag===i.group).map(i=>i.tag);
      row.failures=current.failures;
      writeFileSync(join(out,name+'-'+row.round+'.json'),JSON.stringify(current,null,2)+'\n');
      appendFileSync(join(out,'summary.jsonl'),JSON.stringify(row)+'\n');
      console.log('complete',name,row.round,ledger.ready,ledger.groups,ledger.third,ledger.complete);
      if(!row.clickedMs)process.exitCode=1;
    }
  }finally{await page.close();await server.shutdown()}
}
try{for(const name of names)await run(name)}finally{await browser.close()}
