#!/usr/bin/env node
import {readReceipt,waitReceipt} from './receipt.mjs';
import {fork} from 'node:child_process';
import {randomBytes} from 'node:crypto';
import {mkdirSync,openSync,closeSync,readFileSync,existsSync} from 'node:fs';
import {join} from 'node:path';
import {fileURLToPath} from 'node:url';
import {query,pathFor,root} from './control.mjs';
import {settings} from './settings.mjs';

// Keep the Unix socket address short even when the host invokes an absolute script path.
process.chdir(fileURLToPath(new URL('../',import.meta.url)));

const usage=`swarm show '原话'
swarm warm
swarm show-from SESSION '原话'
swarm start '原话'
swarm begin SESSION '原话'
swarm feedback SESSION ROUND '反馈' [1-1 1-2 ...] [--as=sample|--as=prototype]
swarm wait SESSION CURSOR
swarm status SESSION [ROUND]
swarm stop SESSION ROUND
swarm close SESSION
swarm reopen SESSION`;

async function launch(session,command){
  const dir=pathFor(session);
  if(command.op==='status'){
    if(!existsSync(join(dir,'events.jsonl')))throw new Error('没有可恢复的会话记录');
  }else{
    mkdirSync(root,{recursive:true,mode:0o700});
    mkdirSync(dir,{mode:0o700});
  }
  const log=openSync(join(dir,'worker.log'),'a',0o600);
  const child=fork(new URL('./daemon.mjs',import.meta.url),[],{detached:true,stdio:['ignore',log,log,'ipc']});
  closeSync(log);
  try{
    const reply=await new Promise((resolve,reject)=>{
      child.once('exit',()=>reject(new Error('会话进程启动失败，参见 '+join(dir,'worker.log'))));
      child.once('error',reject);
      child.once('message',resolve);
      child.send({session,command});
    });
    if(reply.error)throw new Error(reply.error);
    return reply;
  }finally{
    if(child.connected)child.disconnect();
    child.unref();
  }
}
function content(value){
  const text=value==='-'?readFileSync(0,'utf8').trim():value;
  if(!text?.trim()||text.length>settings.maxInput)throw new Error('请输入 1 到 '+settings.maxInput+' 个字符');
  return text;
}
async function execute([op,sid,value,...rest]){
  if(op==='start'||op==='show'||op==='warm'){
    if(value!==undefined || (op==='warm'&&sid!==undefined))throw new Error(usage);
    const id=randomBytes(6).toString('hex');
    return launch(id,op==='warm'?{op}:{op:'start',mode:op==='show'?'sample':'prototype',text:content(sid)});
  }
  if(!sid)throw new Error(usage);
  if(op==='reopen')return launch(sid,{op:'status'});
  if(op==='begin'||op==='show-from')return query(sid,{op:'start',mode:op==='begin'?'prototype':'sample',text:content(value)});
  if(op==='feedback'){
    const [message,...refs]=rest;
    let answerTo;
    const mode=refs.at(-1)?.startsWith('--as=')?refs.pop().substring(5):undefined;
    if(refs.at(-2)==='--answer-to'){answerTo=refs.pop();refs.pop()}
    return query(sid,{op,round:Number(value),text:content(message),refs,answerTo,mode});
  }
  if(op==='wait')return waitReceipt(pathFor(sid),Number(value));
  if(op==='status')return readReceipt(pathFor(sid),value===undefined?undefined:Number(value));
  if(['close','stop'].includes(op))return query(sid,{op,round:value===undefined?undefined:Number(value)});
  throw new Error(usage);
}

if(!process.argv[2]||process.argv[2]==='--help')console.log(usage);
else try{
  console.log(JSON.stringify(await execute(process.argv.slice(2)),null,2));
}catch(err){
  const message=['ENOENT','ECONNREFUSED'].includes(err.code)?'会话未连接。使用 reopen 和原会话标识重新挂载。':err.message;
  console.error(JSON.stringify({error:message}));
  process.exitCode=1;
}
