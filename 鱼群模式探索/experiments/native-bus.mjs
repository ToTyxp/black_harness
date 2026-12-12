import {DatabaseSync} from 'node:sqlite';
import {randomBytes,createHash} from 'node:crypto';
import {mkdirSync,chmodSync} from 'node:fs';
import {join} from 'node:path';
import {fileURLToPath} from 'node:url';
import {setTimeout as delay} from 'node:timers/promises';
import {settings} from './settings.mjs';
import {assignGroups} from './ideas.mjs';

const root=fileURLToPath(new URL('../tmp/native/',import.meta.url));
const schema=`
  CREATE TABLE turns (round INTEGER PRIMARY KEY, topic INTEGER, at INTEGER, input TEXT, refs TEXT, source TEXT);
  CREATE TABLE workers (name TEXT PRIMARY KEY, phase TEXT, last INTEGER, at INTEGER);
  CREATE TABLE items (round INTEGER, tag TEXT PRIMARY KEY, author TEXT, at INTEGER, title TEXT,
    sample TEXT, signature TEXT);
  CREATE INDEX items_round ON items(round);
  CREATE TABLE closed (at INTEGER);
`;

function sessionFile(id){
  if(!/^[a-f0-9]{12}$/.test(id))throw new Error('无效场次');
  return join(root,id,'native.db');
}
export function createNativeSession(){
  const id=randomBytes(6).toString('hex');
  const path=sessionFile(id);
  mkdirSync(root,{recursive:true,mode:0o700});
  mkdirSync(join(root,id),{mode:0o700});
  const db=new DatabaseSync(path);
  try{db.exec(schema);chmodSync(path,0o600)}finally{db.close()}
  return id;
}
function text(value,limit){
  if(typeof value!=='string'||!value.trim()||value.length>limit)throw new Error('内容为空或过长');
  return value;
}
function nameOf(author){
  if(typeof author!=='string'||!/^[-_a-zA-Z0-9]+$/.test(author))throw new Error('无效的创作者标识');
}
function checkRound(value,current){
  if(!Number.isSafeInteger(value)||value!==current)throw new Error('轮次已变更，请核对当前稿件');
}
export function openNativeSession(id,policy=settings,readOnly=false){
  const db=new DatabaseSync(sessionFile(id),{readOnly,open:true});
  db.exec('PRAGMA busy_timeout = '+policy.nativeBusyMs);
  const one=(q,...params)=>db.prepare(q).get(...params);
  const all=(q,...params)=>db.prepare(q).all(...params).map(row=>({...row}));
  const run=(q,...params)=>db.prepare(q).run(...params);
  // 声明与分组首次写入才建表，旧场次也可只读回看。
  const hasTable=name=>!!one("SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?",name);
  const latest=()=>one('SELECT * FROM turns ORDER BY round DESC LIMIT 1');
  const closed=()=>!!one('SELECT 1 FROM closed');
  const current=()=>latest()?.round??0;
  const worker=author=>one('SELECT * FROM workers WHERE name=?',author);
  function tx(action,read=false){
    db.exec(read?'BEGIN':'BEGIN IMMEDIATE');
    try{const result=action();db.exec('COMMIT');return result}
    catch(err){db.exec('ROLLBACK');throw err}
  }
  function assertActive(){if(closed())throw new Error('本场已结束')}
  function assertWorking(author,round){
    const w=worker(author);
    if(!w||w.last!==round||w.phase!=='working')throw new Error('未领取或本轮已经交稿');
  }
  function declarations(round){
    if(!hasTable('declarations'))return [];
    return all('SELECT author,text FROM declarations WHERE round=? ORDER BY rowid',round);
  }
  const neighbors=round=>all('SELECT tag,title FROM items WHERE round=? ORDER BY rowid',round);
  function resolveRefs(topic,refs){
    if(!Array.isArray(refs)||refs.length!==new Set(refs).size)throw new Error('引用应为不重复的编号');
    return refs.map(tag=>{
      const row=one('SELECT tag,title,sample FROM items JOIN turns USING(round) WHERE tag=? AND topic=?',tag,topic);
      if(!row)throw new Error('该题没有这份作品：'+tag);
      return {...row};
    });
  }
  function post({round,input,revise=false,refs=[],source='unspecified'}){
    const body=text(input,policy.maxInput);
    if(!['user','proxy','unspecified'].includes(source))throw new Error('输入来源无效');
    return tx(()=>{
      assertActive();
      const previous=latest();
      checkRound(round,previous?.round??0);
      if(revise&&!previous)throw new Error('暂无可以延续的题目');
      if(!revise&&refs.length)throw new Error('新题不能携带旧稿');
      const next=round+1,topic=revise?previous.topic:next;
      resolveRefs(topic,refs);
      const at=Date.now();
      run('INSERT INTO turns VALUES(?,?,?,?,?,?)',next,topic,at,body,JSON.stringify(refs),source);
      // 只保留最新一轮的命中。尚未领取的通知随下一次发题一起替换，候场期限不变。
      const interrupted=previous&&one("SELECT 1 FROM workers WHERE phase='working' AND last=?",round)
        &&!one('SELECT 1 FROM items WHERE round=?',round);
      run("UPDATE workers SET phase=? WHERE phase IN ('standby','interrupted')",interrupted?'interrupted':'standby');
      return {id,round:next,at};
    });
  }
  function task(turn,author){
    const inputs=all('SELECT round,input,refs,source FROM turns WHERE topic=? ORDER BY round',turn.topic);
    const context=inputs.map(row=>({...row,refs:resolveRefs(turn.topic,JSON.parse(row.refs))}));
    return {id,author,round:turn.round,ageMs:Date.now()-turn.at,context,
      declarations:declarations(turn.round),neighbors:neighbors(turn.round)};
  }
  function claim(author,turn){
    const data=task(turn,author);
    run("INSERT OR REPLACE INTO workers VALUES(?,'working',?,?)",author,turn.round,Date.now());
    return data;
  }
  async function take(author,{interrupt=false}={}){
    nameOf(author);
    if(typeof interrupt!=='boolean')throw new Error('候场参数无效');
    const result=tx(()=>{
      if(closed())return {id,status:'ended'};
      const turn=latest(),w=worker(author),at=Date.now();
      if(['waiting','standby','interrupted'].includes(w?.phase)&&at-w.at<policy.nativeStandbyMs)
        throw new Error('创作者已在候场');
      if(w?.phase==='working'&&w.last===turn?.round)throw new Error('本轮已接题，不能重复领取');
      if(!interrupt&&turn&&turn.round>(w?.last??0))return claim(author,turn);
      run('INSERT OR REPLACE INTO workers VALUES(?,?,?,?)',author,interrupt?'standby':'waiting',w?.last??0,at);
      return {waitingSince:at};
    });
    return result.waitingSince===undefined?result:waitForTask(author,result.waitingSince);
  }
  async function waitForTask(author,at){
    const until=at+policy.nativeStandbyMs;
    const ready=()=>one(`SELECT 1 FROM workers WHERE name=? AND at=? AND
      (phase='interrupted' OR (phase='waiting' AND last<(SELECT max(round) FROM turns)))`,author,at);
    while(Date.now()<until){
      if(closed())return {id,status:'ended'};
      if(ready()){
        const data=tx(()=>{
          if(closed())return {id,status:'ended'};
          if(Date.now()<until&&ready())return claim(author,latest());
        });
        if(data)return data;
      }
      await delay(Math.min(policy.nativePollMs,until-Date.now()));
    }
    return tx(()=>{
      run("UPDATE workers SET phase='idle' WHERE name=? AND phase IN ('waiting','standby','interrupted') AND at=?",author,at);
      return {id,status:closed()?'ended':'idle'};
    });
  }
  function declare({round,author,text:direction}){
    nameOf(author);
    text(direction,policy.maxInput);
    return tx(()=>{
      assertActive();
      checkRound(round,current());
      assertWorking(author,round);
      const previous=declarations(round);
      if(previous.some(d=>d.author===author))throw new Error('本轮已经声明方向');
      db.exec('CREATE TABLE IF NOT EXISTS declarations (round INTEGER, author TEXT, text TEXT, PRIMARY KEY(round,author))');
      run('INSERT INTO declarations VALUES(?,?,?)',round,author,direction);
      return {id,round,author,declarations:previous,neighbors:neighbors(round)};
    });
  }
  function give({round,author,title,sample,standby}){
    const result=giveMany({round,author,items:[{title,sample}],standby});
    if(standby)return result;
    const {tags,...receipt}=result;
    return tags?{...receipt,tag:tags[0]}:receipt;
  }
  function giveMany({round,author,items,standby=false}){
    nameOf(author);
    if(typeof standby!=='boolean')throw new Error('候场参数无效');
    if(!Number.isSafeInteger(round)||round<1)throw new Error('交稿轮次无效');
    if(!Array.isArray(items)||!items.length)throw new Error('交稿应为非空作品数组');
    const works=Array.from(items,item=>{
      const title=text(item?.title,policy.maxInput);
      const sample=text(item?.sample,policy.nativeSampleLimit);
      const signature=createHash('sha256').update(sample.normalize('NFC').replace(/\r\n/g,'\n')).digest('hex');
      return {title,sample,signature};
    });
    const result=tx(()=>{
      const turn=latest();
      if(!turn||turn.round<round)throw new Error('未发出该轮');
      if(closed()||turn.round!==round)return {id,round,status:'superseded'};
      assertWorking(author,round);
      // 旧场次按轮次和作者唯一，只续交单稿，保留原表与归档。
      if(works.length>1&&one(`SELECT 1 FROM pragma_index_list('items') idx
        JOIN pragma_index_info(idx.name) col WHERE idx."unique" AND col.name='author'`))
        throw new Error('旧场次仅支持单稿，请在新场次一次交多稿');
      const at=Date.now(),count=one('SELECT count(*) n FROM items WHERE round=?',round).n;
      const insert=db.prepare('INSERT INTO items VALUES(?,?,?,?,?,?,?)');
      const tags=works.map(({title,sample,signature},i)=>{
        const tag=round+'-'+(count+i+1);
        insert.run(round,tag,author,at,title,sample,signature);
        return tag;
      });
      run("UPDATE workers SET phase=?,at=? WHERE name=?",standby?'standby':'delivered',at,author);
      if(standby)return {waitingSince:at};
      return {id,round,tags,ms:at-turn.at,status:'delivered'};
    });
    return result.waitingSince===undefined?result:waitForTask(author,result.waitingSince);
  }
  function group({round,groups}){
    return tx(()=>{
      assertActive();
      checkRound(round,latest()?.round);
      if(!Array.isArray(groups))throw new Error('分组应为数组');
      const remaining=new Set(all('SELECT tag FROM items WHERE round=?',round).map(i=>i.tag));
      for(const members of groups){
        if(!Array.isArray(members)||members.length<2)throw new Error('每组至少需要两件作品');
        for(const tag of members){
          if(!remaining.delete(tag))throw new Error('本轮作品编号无效或重复');
        }
      }
      db.exec('CREATE TABLE IF NOT EXISTS semantic_groups (round INTEGER PRIMARY KEY, groups_json TEXT)');
      run('INSERT OR REPLACE INTO semantic_groups VALUES(?,?)',round,JSON.stringify(groups));
      return {id,round,semanticGroups:groups};
    });
  }
  function readGroups(round){
    if(!hasTable('semantic_groups'))return [];
    const row=one('SELECT groups_json FROM semantic_groups WHERE round=?',round);
    return row?JSON.parse(row.groups_json):[];
  }
  function status(round){
    return tx(()=>{
      const top=current(),viewing=round??top;
      const turn=one('SELECT * FROM turns WHERE round=?',viewing);
      if(!turn&&(viewing!==0||top!==0))throw new Error('未找到该轮');
      const items=all('SELECT * FROM items WHERE round=? ORDER BY rowid',viewing);
      const semanticGroups=readGroups(viewing);
      const index=new Map(items.map((item,i)=>[item.tag,i]));
      const groups=assignGroups(items.map(item=>({id:item.tag,hash:item.signature})),
        semanticGroups.map(members=>members.map(tag=>index.get(tag))));
      for(const item of items){
        item.ms=item.at-turn.at;
        item.group=groups[item.tag];
        delete item.signature;
      }
      const ended=closed();
      const cutoff=Date.now()-policy.nativeStandbyMs;
      const available=ended?[]:all("SELECT name FROM workers WHERE phase='waiting' AND last=? AND at>? ORDER BY name",top,cutoff).map(x=>x.name);
      const standby=ended?[]:all("SELECT name FROM workers WHERE phase='standby' AND at>? ORDER BY name",cutoff).map(x=>x.name);
      return {id,round:top,viewing,ended,available,standby,items,semanticGroups,declarations:declarations(viewing),
        ...(turn?{input:turn.input,source:turn.source,topic:turn.topic,refs:JSON.parse(turn.refs),at:turn.at}:{})};
    },true);
  }
  async function wait(round,count=0){
    if(!Number.isSafeInteger(round)||round<1||!Number.isSafeInteger(count)||count<0)
      throw new Error('等待的轮次或交稿数量无效');
    const until=Date.now()+policy.nativeFirstMs;
    while(true){
      const state=status(round);
      if(state.ended||state.round!==round||state.items.length>count||Date.now()>=until)return state;
      await delay(policy.nativePollMs);
    }
  }
  function end(){
    return tx(()=>{
      if(!closed())run('INSERT INTO closed VALUES(?)',Date.now());
      return {id,status:'ended'};
    });
  }
  return {post,take,declare,give,giveMany,group,status,wait,end,close:()=>db.close()};
}
