#!/usr/bin/env node
import {readFileSync} from 'node:fs';
import {createNativeSession,openNativeSession} from './native-bus.mjs';

const help=`node experiments/native.mjs open [--panorama]
  take ID AUTHOR [--interrupt]
  declare ID AUTHOR ROUND TEXT [--wave=N]
  post ID CURRENT TEXT [--proxy|--user] [--first]
  revise ID CURRENT TEXT [TAG...] [--report=REPORT_ID] [--proxy|--user] [--first]
  give ID AUTHOR ROUND TITLE SAMPLE [--wave=N] [--stay|--standby]
  give-many ID AUTHOR ROUND JSON [--wave=N] [--stay|--standby]
  checkpoint ID ROUND WAVE JSON
  preview ID ROUND JSON
  publish ID ROUND JSON [--preview=PREVIEW_ID]
  report ID [ROUND]
  group ID ROUND JSON
  status ID [ROUND]
  wait ID ROUND [COUNT] [--wave=N]
  end ID

全景交付前先核对 preview 的 markdown 和 reading，发布时用 --preview= 传回该版 previewId。`;
const body=s=>s==='-'?readFileSync(0,'utf8'):s;
function parseFlags(tail){
  const reports=tail.filter(v=>v.startsWith('--report='));
  const flags=tail.filter(v=>v.startsWith('--')&&!v.startsWith('--report='));
  if(reports.length>1||new Set(flags).size!==flags.length||flags.some(v=>!['--user','--proxy','--first'].includes(v))||
     (flags.includes('--user')&&flags.includes('--proxy')))throw new Error('发题参数无效');
  const source=flags.includes('--user')?'user':flags.includes('--proxy')?'proxy':'unspecified';
  return {source,first:flags.includes('--first'),refs:tail.filter(v=>!v.startsWith('--')),reportId:reports[0]?.slice(9)};
}
async function main([op,id,...args]){
  if(!op||op==='--help')return help;
  if(op==='open'){
    if(args.length||(id!==undefined&&id!=='--panorama'))throw new Error(help);
    return {id:createNativeSession({panorama:id==='--panorama'}),round:0};
  }
  if(!id)throw new Error(help);
  const giveArgs=op==='give'?4:op==='give-many'?3:0;
  let wave;
  if(giveArgs||op==='declare'||op==='wait'){
    const start=giveArgs||(op==='declare'?3:1);
    const index=args.findIndex((v,i)=>i>=start&&v.startsWith('--wave='));
    if(index>=0){
      const [flag]=args.splice(index,1);
      if(!/^--wave=[1-9]\d*$/.test(flag))throw new Error(help);
      wave=Number(flag.slice(7));
    }
  }
  const accepts=(n,...flags)=>args.length===n||(args.length===n+1&&flags.includes(args[n]));
  if(op==='preview'||op==='publish'){
    const hasPreview=op==='publish'&&args.length===3&&/^--preview=\S+$/.test(args[2]);
    if((args.length!==2&&!hasPreview)||args[0].startsWith('--')||args[1].startsWith('--'))throw new Error(help);
  }
  if(((op==='status'||op==='report')&&args.length>1)||(op==='end'&&args.length)||
     (op==='wait'&&args.length>2)||
     (op==='take'&&(!accepts(1,'--interrupt')||args[0]==='--interrupt'))||
     ((op==='declare'||op==='checkpoint')&&args.length!==3)||(op==='group'&&args.length!==2)||
     (giveArgs&&!accepts(giveArgs,'--stay','--standby')))throw new Error(help);
  const bus=openNativeSession(id,undefined,['wait','status','report','preview'].includes(op));
  try{
    if(op==='status')return bus.status(args.length?Number(args[0]):undefined);
    if(op==='report')return bus.getReport(args.length?Number(args[0]):undefined);
    if(op==='preview'||op==='publish'){
      const request={round:Number(args[0]),draft:JSON.parse(body(args[1]))};
      if(op==='preview')return bus.previewReport(request);
      if(args.length===3)request.previewId=args[2].slice('--preview='.length);
      return bus.publishReport(request);
    }
    if(op==='end')return bus.end();
    if(op==='wait')return await bus.wait(Number(args[0]),Number(args[1]??0),wave);
    if(op==='take')return await bus.take(args[0],{interrupt:args[1]==='--interrupt'});
    if(op==='group')return bus.group({round:Number(args[0]),groups:JSON.parse(body(args[1]))});
    if(op==='checkpoint'){
      const {seen,novel,action,reason,pins}=JSON.parse(body(args[2]));
      return bus.checkpoint({round:Number(args[0]),wave:Number(args[1]),seen,novel,action,reason,pins});
    }
    if(op==='declare'){
      const [author,n,input]=args;
      return bus.declare({round:Number(n),wave,author,text:body(input)});
    }
    if(giveArgs){
      const [author,n,payload,input]=args,round=Number(n);
      const options={round,wave,author,standby:args[giveArgs]==='--standby'};
      const result=op==='give'?bus.give({...options,title:payload,sample:body(input)}):
        bus.giveMany({...options,items:JSON.parse(body(payload))});
      if(args[giveArgs]==='--stay')return await bus.take(author);
      return await result;
    }
    if(op==='post'||op==='revise'){
      const [n,input,...tail]=args;
      const {first,...options}=parseFlags(tail);
      if(/^--report(?:=|$)/.test(input)||(options.reportId!==undefined&&['--user','--proxy','--first'].includes(input)))
        throw new Error('请提供反馈原文');
      const result=bus.post({round:Number(n),input:body(input),revise:op==='revise',...options});
      return first?await bus.wait(result.round,0,result.wave):result;
    }
    throw new Error(help);
  }finally{bus.close()}
}
try{
  const result=await main(process.argv.slice(2));
  console.log(typeof result==='string'?result:JSON.stringify(result));
}catch(e){console.error(JSON.stringify({error:e.message}));process.exitCode=1}
