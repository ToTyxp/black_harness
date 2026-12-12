#!/usr/bin/env node
import {readFileSync} from 'node:fs';
import {createNativeSession,openNativeSession} from './native-bus.mjs';

const help=`node experiments/native.mjs open
  take ID AUTHOR [--interrupt]
  declare ID AUTHOR ROUND TEXT
  post|revise ID CURRENT TEXT [TAG...] [--proxy|--user] [--first]
  give ID AUTHOR ROUND TITLE SAMPLE [--stay|--standby]
  give-many ID AUTHOR ROUND JSON [--stay|--standby]
  group ID ROUND JSON
  status ID [ROUND]
  wait ID ROUND [COUNT]
  end ID`;
const body=s=>s==='-'?readFileSync(0,'utf8'):s;
function parseFlags(tail){
  const flags=tail.filter(v=>v.startsWith('--'));
  if(new Set(flags).size!==flags.length||flags.some(v=>!['--user','--proxy','--first'].includes(v))||
     (flags.includes('--user')&&flags.includes('--proxy')))throw new Error('发题参数无效');
  const source=flags.includes('--user')?'user':flags.includes('--proxy')?'proxy':'unspecified';
  return {source,first:flags.includes('--first'),refs:tail.filter(v=>!v.startsWith('--'))};
}
async function main([op,id,...args]){
  if(!op||op==='--help')return help;
  if(op==='open'){
    if(id!==undefined)throw new Error(help);
    return {id:createNativeSession(),round:0};
  }
  if(!id)throw new Error(help);
  const giveArgs=op==='give'?4:op==='give-many'?3:0;
  const accepts=(n,...flags)=>args.length===n||(args.length===n+1&&flags.includes(args[n]));
  if((op==='status'&&args.length>1)||(op==='end'&&args.length)||
     (op==='wait'&&args.length>2)||
     (op==='take'&&(!accepts(1,'--interrupt')||args[0]==='--interrupt'))||
     (op==='declare'&&args.length!==3)||(op==='group'&&args.length!==2)||
     (giveArgs&&!accepts(giveArgs,'--stay','--standby')))throw new Error(help);
  const bus=openNativeSession(id,undefined,op==='wait'||op==='status');
  try{
    if(op==='status')return bus.status(args.length?Number(args[0]):undefined);
    if(op==='end')return bus.end();
    if(op==='wait')return await bus.wait(Number(args[0]),Number(args[1]??0));
    if(op==='take')return await bus.take(args[0],{interrupt:args[1]==='--interrupt'});
    if(op==='group')return bus.group({round:Number(args[0]),groups:JSON.parse(body(args[1]))});
    if(op==='declare'){
      const [author,n,input]=args;
      return bus.declare({round:Number(n),author,text:body(input)});
    }
    if(giveArgs){
      const [author,n,payload,input]=args,round=Number(n);
      const options={round,author,standby:args[giveArgs]==='--standby'};
      const result=op==='give'?bus.give({...options,title:payload,sample:body(input)}):
        bus.giveMany({...options,items:JSON.parse(body(payload))});
      if(args[giveArgs]==='--stay')return await bus.take(author);
      return await result;
    }
    if(op==='post'||op==='revise'){
      const [n,input,...tail]=args;
      const {refs,source,first}=parseFlags(tail);
      const result=bus.post({round:Number(n),input:body(input),revise:op==='revise',refs,source});
      return first?await bus.wait(result.round):result;
    }
    throw new Error(help);
  }finally{bus.close()}
}
try{
  const result=await main(process.argv.slice(2));
  console.log(typeof result==='string'?result:JSON.stringify(result));
}catch(e){console.error(JSON.stringify({error:e.message}));process.exitCode=1}
