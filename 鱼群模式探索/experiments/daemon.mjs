import {serveControl} from './control.mjs';
import {settings} from './settings.mjs';
import {openFleet} from './fleet.mjs';
const openProbe=async(policy)=>(await import('./probe.mjs')).openProbe(policy);
import {createSession} from './session.mjs';

process.once('message',async({session,command})=>{
  let server;
  try{
    server=await serveControl(session,dir=>createSession({session,dir,policy:settings,openProbe,openFleet}));
    process.once('SIGTERM',server.shutdown);
    process.once('SIGINT',server.shutdown);
    const reply=await server.command(command);
    process.send(reply);
  }catch(err){
    await server?.shutdown();
    process.send({error:err.code==='EADDRINUSE'?'此会话已挂载。使用 status 查看。':err.message});
  }
});
