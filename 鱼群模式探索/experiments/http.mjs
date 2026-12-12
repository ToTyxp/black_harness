import { createServer } from 'node:http';
import { readFileSync } from 'node:fs';
import { once } from 'node:events';
import { artifactHeaders } from './probe.mjs';
import { InputError } from './studio.mjs';

const files=new Map([
  ['/',['index.html','text/html']],
  ['/trial.css',['trial.css','text/css']],
  ['/trial.mjs',['trial.mjs','text/javascript']]
]);
const sse=state=>'data: '+JSON.stringify(state)+'\n\n';
async function command(req,limit){
  if(req.headers['x-swarm']!=='1' || req.headers['content-type']?.split(';')[0]!=='application/json')
    throw new InputError('无效的请求来源',403);
  const parts=[];
  let total=0;
  for await (const bytes of req) {
    total+=bytes.length;
    if(total>limit) throw new InputError('输入过长',413);
    parts.push(bytes);
  }
  try{return JSON.parse(Buffer.concat(parts).toString())}catch{throw new InputError('无法读取输入')}
}

export async function listen({create,policy,port=0}){
  const viewers=new Set();
  const lab=create(state=>{for(const client of viewers)client.write(sse(state))});
  let origin;
  const server=createServer(async(req,res)=>{
    const json=(status,data)=>{
      res.writeHead(status,{'content-type':'application/json; charset=utf-8'});
      res.end(JSON.stringify(data));
    };
    res.setHeader('cache-control','no-store');
    res.setHeader('x-content-type-options','nosniff');
    res.setHeader('referrer-policy','no-referrer');
    try{
      if('http://'+req.headers.host!==origin || (req.headers.origin && req.headers.origin!==origin))
        throw new InputError('只允许本机试用入口',403);
      const path=req.url;
      if(req.method==='POST' && path==='/api/command'){
        const input=await command(req,policy.maxCommandBytes);
        return json(200,lab.submit(input));
      }
      if(req.method!=='GET') throw new InputError('不支持的操作',405);
      if(path==='/api/state') return json(200,lab.state());
      if(path==='/api/events'){
        res.writeHead(200,{'content-type':'text/event-stream','connection':'keep-alive'});
        viewers.add(res);
        res.on('close',()=>viewers.delete(res));
        res.write(sse(lab.state()));
        return;
      }
      if(files.has(path)){
        const [name,type]=files.get(path);
        const body=readFileSync(new URL('./trial/'+name,import.meta.url));
        res.writeHead(200,{'content-type':type+'; charset=utf-8',
          'content-security-policy':"default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; frame-src 'self'; frame-ancestors 'none'; object-src 'none'; base-uri 'none'; form-action 'none'"});
        return res.end(body);
      }
      const match=path.match(/^\/p\/([a-f0-9-]+)$/);
      const file=match && lab.artifact(match[1]);
      if(!file) throw new InputError('找不到作品',404);
      const html=readFileSync(file);
      res.writeHead(200,artifactHeaders);
      res.end(html);
    }catch(err){
      if(err instanceof InputError) return json(err.status,{error:err.message});
      console.error(err);
      json(500,{error:'试用服务遇到错误，请查看本地终端。'});
    }
  });
  server.listen(port,'127.0.0.1');
  try{await once(server,'listening')}catch(err){await lab.close();throw err}
  origin='http://127.0.0.1:'+server.address().port;
  return {origin,close:async()=>{
    for(const client of viewers) client.end();
    const closing=new Promise(resolve=>server.close(resolve));
    server.closeAllConnections();
    await Promise.all([closing,lab.close()]);
  }};
}
