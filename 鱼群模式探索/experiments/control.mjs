import { createServer, createConnection } from 'node:net';
import {once} from 'node:events';
import {join,relative} from 'node:path';
import {fileURLToPath} from 'node:url';
import {settings} from './settings.mjs';

export const root=fileURLToPath(new URL('../tmp/sessions/',import.meta.url));
export function pathFor(session){
  if(!/^[0-9a-f]{12}$/.test(session))throw new Error('会话标识应为 12 位十六进制');
  return join(root,session);
}
function address(session){
  const file=relative(process.cwd(),join(pathFor(session),'control.sock'));
  if(Buffer.byteLength(file)>103) throw new Error('本地套接字路径过长');
  return file;
}
export async function query(session,cmd){
  const payload=Buffer.from(JSON.stringify(cmd));
  if(payload.length>settings.maxCommandBytes)throw new Error('命令过长');
  const socket=createConnection(address(session));
  socket.setTimeout(settings.controlMs,()=>socket.destroy(new Error('本地会话未响应')));
  try{
    await once(socket,'connect');
    socket.end(payload);
    const parts=[];
    for await (const bytes of socket)parts.push(bytes);
    const reply=JSON.parse(Buffer.concat(parts).toString());
    if(reply.error)throw new Error(reply.error);
    return reply;
  }finally{socket.destroy()}
}

export async function serveControl(session,create){
  let client,timeout,stopping=false;
  const control=createServer({allowHalfOpen:true},socket=>{
    const chunks=[];
    let size=0;
    socket.setTimeout(settings.controlMs,()=>socket.destroy());
    socket.on('error',()=>socket.destroy());
    socket.on('data',chunk=>{
      size+=chunk.length;
      if(size>settings.maxCommandBytes)socket.destroy();
      else chunks.push(chunk);
    });
    socket.on('end',async()=>{
      try{
        resetClock();
        const cmd=JSON.parse(Buffer.concat(chunks).toString());
        if(cmd.op==='close'){
          await shutdown();
          socket.end(JSON.stringify({session,status:'closed'}));
          return;
        }
        if(stopping)throw new Error('会话已关闭');
        const reply=await (await client).command(cmd);
        socket.end(JSON.stringify(reply));
      }catch(err){socket.end(JSON.stringify({error:err.message}))}
    });
  });
  control.listen(address(session));
  await once(control,'listening');
  async function shutdown(){
    if(stopping)return;
    stopping=true;
    clearTimeout(timeout);
    control.close();
    await (await client.catch(()=>null))?.close();
  }
  function resetClock(){
    clearTimeout(timeout);
    if(!stopping)timeout=setTimeout(shutdown,settings.sessionIdleMs);
  }
  resetClock();
  client=create(pathFor(session));
  try{
    const live=await client;
    return {command:live.command,shutdown};
  }catch(err){await shutdown();throw err}
}
