import {DatabaseSync} from 'node:sqlite';
import {randomBytes,createHash} from 'node:crypto';
import {mkdirSync,chmodSync} from 'node:fs';
import {join} from 'node:path';
import {fileURLToPath} from 'node:url';
import {setTimeout as delay} from 'node:timers/promises';
import {settings} from './settings.mjs';
import {assignGroups} from './ideas.mjs';
import {waveSchema,decideWave} from './native-waves.mjs';
import {buildPanorama,validatePins} from './panorama.mjs';
import {previewReading} from './panorama-reading.mjs';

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
export function createNativeSession({panorama=false}={}){
  if(typeof panorama!=='boolean')throw new Error('全景参数无效');
  const id=randomBytes(6).toString('hex');
  const path=sessionFile(id);
  mkdirSync(root,{recursive:true,mode:0o700});
  mkdirSync(join(root,id),{mode:0o700});
  const db=new DatabaseSync(path);
  try{db.exec(schema+(panorama?waveSchema:''));chmodSync(path,0o600)}finally{db.close()}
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
  // 只探测已有表，旧场次无需迁移即可只读回看。
  const hasTable=name=>!!one("SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?",name);
  const panorama=hasTable('waves');
  const latest=()=>one(panorama?
    `SELECT turns.*,dispatch,wave,endedAt FROM waves JOIN turns USING(round) ORDER BY dispatch DESC LIMIT 1`:
    'SELECT *,round AS dispatch FROM turns ORDER BY round DESC LIMIT 1');
  const closed=()=>!!one('SELECT 1 FROM closed');
  const worker=author=>one('SELECT * FROM workers WHERE name=?',author);
  function tx(action,read=false){
    db.exec(read?'BEGIN':'BEGIN IMMEDIATE');
    try{const result=action();db.exec('COMMIT');return result}
    catch(err){db.exec('ROLLBACK');throw err}
  }
  function assertActive(){if(closed())throw new Error('本场已结束')}
  function checkWave(wave){
    if(!panorama&&wave!==undefined)throw new Error('直交场次不接受批次');
    if(panorama&&(!Number.isSafeInteger(wave)||wave<1))throw new Error('请指定有效批次 wave');
  }
  function collecting(round,wave){
    assertActive();
    const turn=latest();
    checkRound(round,turn?.round);
    if(turn.endedAt!=null)throw new Error('本轮已封存');
    if(wave!==undefined&&wave!==turn.wave)throw new Error('批次已变更');
    return turn;
  }
  function assertWorking(author,turn){
    const w=worker(author);
    if(!w||w.last!==turn.dispatch||w.phase!=='working')throw new Error('未领取或本轮已经交稿');
  }
  function readWaves(round){
    return all('SELECT wave,at,endedAt,decision FROM waves WHERE round=? ORDER BY wave',round)
      .map(({decision,...row})=>decision?{...row,...JSON.parse(decision)}:row);
  }
  function closeWave(turn,at,decision){
    const unfinished=all("SELECT name FROM workers WHERE phase='working' AND last=? ORDER BY name",turn.dispatch)
      .map(w=>w.name);
    run('UPDATE waves SET endedAt=?,decision=? WHERE dispatch=?',at,JSON.stringify({...decision,unfinished}),turn.dispatch);
    // 尚未领取的转向通知只属于当时的首批。
    run("UPDATE workers SET phase='standby' WHERE phase='interrupted'");
  }
  const wavePins=waves=>waves.flatMap(w=>w.pins??[]);
  function checkpoint({round,wave,seen,novel,action,reason,pins}){
    if(!panorama)throw new Error('仅全景场次可评审批次');
    checkWave(wave);
    text(reason,policy.maxInput);
    return tx(()=>{
      const turn=collecting(round,wave);
      const items=all('SELECT tag,wave FROM items WHERE round=? ORDER BY rowid',round);
      const waves=readWaves(round);
      const decision=decideWave({seen,novel,action,reason},items,waves);
      if(pins!==undefined)decision.pins=validatePins(pins,seen,wavePins(waves));
      const at=Date.now();
      closeWave(turn,at,decision);
      if(decision.action==='expand')run('INSERT INTO waves(round,wave,at) VALUES(?,?,?)',round,wave+1,at);
      return {id,round,...waveState(round)};
    });
  }
  function declarations(round){
    if(panorama)return all('SELECT author,text,wave FROM declarations WHERE round=? ORDER BY rowid',round);
    if(!hasTable('declarations'))return [];
    return all('SELECT author,text FROM declarations WHERE round=? ORDER BY rowid',round);
  }
  const neighbors=round=>all('SELECT tag,title FROM items WHERE round=? ORDER BY rowid',round);
  function feedback(topic,refs,reportId){
    if(!Array.isArray(refs)||refs.length!==new Set(refs).size)throw new Error('引用应为不重复的编号');
    let report,items;
    if(reportId!==undefined){
      if(!panorama||typeof reportId!=='string'||!hasTable('reports'))throw new Error('报告引用无效');
      const row=one('SELECT snapshot FROM reports WHERE reportId=?',reportId);
      if(!row)throw new Error('本场没有这份报告');
      const snapshot=JSON.parse(row.snapshot);
      if(snapshot.topic!==topic)throw new Error('不能跨题引用报告');
      const {round,title,markdown}=snapshot;
      report={round,title,markdown};
      items=new Map(snapshot.items.map(item=>[item.tag,item]));
    }
    const originals=Array.from(refs,tag=>{
      if(typeof tag!=='string')throw new Error('作品编号无效');
      const row=items?items.get(tag):one('SELECT title,sample FROM items JOIN turns USING(round) WHERE tag=? AND topic=?',tag,topic);
      if(!row)throw new Error((items?'该报告没有这份作品：':'该题没有这份作品：')+tag);
      return {tag,title:row.title,sample:row.sample};
    });
    return {refs:originals,...(report?{reportId,report}:{})};
  }
  function post({round,input,revise=false,refs=[],source='unspecified',reportId}){
    const body=text(input,policy.maxInput);
    if(typeof revise!=='boolean')throw new Error('改口参数无效');
    if(!['user','proxy','unspecified'].includes(source))throw new Error('输入来源无效');
    return tx(()=>{
      assertActive();
      const previous=latest();
      checkRound(round,previous?.round??0);
      if(revise&&!previous)throw new Error('暂无可以延续的题目');
      if(!revise&&(refs.length||reportId!==undefined))throw new Error('新题不能携带旧稿或报告');
      const next=round+1,topic=revise?previous.topic:next;
      feedback(topic,refs,reportId);
      const at=Date.now();
      // 只保留最新一轮的命中。尚未领取的通知随下一次发题一起替换，候场期限不变。
      const interrupted=previous&&previous.endedAt==null&&one("SELECT 1 FROM workers WHERE phase='working' AND last=?",previous.dispatch)
        &&!one('SELECT 1 FROM items WHERE round=?',round);
      if(panorama&&previous&&previous.endedAt==null)closeWave(previous,at,{action:'superseded',reason:'用户已发新一轮'});
      run('INSERT INTO turns(round,topic,at,input,refs,source) VALUES(?,?,?,?,?,?)',next,topic,at,body,JSON.stringify(refs),source);
      if(reportId!==undefined)run('UPDATE turns SET feedbackReportId=? WHERE round=?',reportId,next);
      if(panorama)run('INSERT INTO waves(round,wave,at) VALUES(?,1,?)',next,at);
      run("UPDATE workers SET phase=? WHERE phase IN ('standby','interrupted')",interrupted?'interrupted':'standby');
      return {id,round:next,at,...(panorama?{wave:1,phase:'collecting'}:{})};
    });
  }
  function task(turn,author){
    const inputs=all('SELECT * FROM turns WHERE topic=? ORDER BY round',turn.topic);
    const context=inputs.map(({round,input,source,refs,feedbackReportId})=>({
      round,input,source,...feedback(turn.topic,JSON.parse(refs),feedbackReportId??undefined)
    }));
    return {id,author,round:turn.round,ageMs:Date.now()-turn.at,context,
      declarations:declarations(turn.round),neighbors:neighbors(turn.round),
      ...(panorama?collection(turn):{})};
  }
  function claim(author,turn){
    const data=task(turn,author);
    run("INSERT OR REPLACE INTO workers VALUES(?,'working',?,?)",author,turn.dispatch,Date.now());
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
      if(turn&&turn.endedAt==null){
        if(w?.phase==='working'&&w.last===turn.dispatch)throw new Error('本轮已接题，不能重复领取');
        if(!interrupt&&turn.dispatch>(w?.last??0))return claim(author,turn);
      }
      const last=turn?.endedAt!=null?turn.dispatch:w?.last??0;
      run('INSERT OR REPLACE INTO workers VALUES(?,?,?,?)',author,interrupt?'standby':'waiting',last,at);
      return {waitingSince:at};
    });
    return result.waitingSince===undefined?result:waitForTask(author,result.waitingSince);
  }
  async function waitForTask(author,at){
    const until=at+policy.nativeStandbyMs;
    const ready=()=>{
      const w=worker(author);
      if(w?.at!==at)return;
      const turn=latest();
      if(turn&&turn.endedAt==null&&(w.phase==='interrupted'||(w.phase==='waiting'&&w.last<turn.dispatch)))return turn;
    };
    while(Date.now()<until){
      if(closed())return {id,status:'ended'};
      if(ready()){
        const data=tx(()=>{
          if(closed())return {id,status:'ended'};
          const turn=ready();
          if(Date.now()<until&&turn)return claim(author,turn);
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
  function declare({round,wave,author,text:direction}){
    nameOf(author);
    checkWave(wave);
    text(direction,policy.maxInput);
    return tx(()=>{
      const turn=collecting(round,wave);
      assertWorking(author,turn);
      const previous=declarations(round);
      if(previous.some(d=>d.author===author&&d.wave===wave))throw new Error('本轮已经声明方向');
      if(panorama)run('INSERT INTO declarations VALUES(?,?,?,?)',round,author,direction,wave);
      else{
        db.exec('CREATE TABLE IF NOT EXISTS declarations (round INTEGER, author TEXT, text TEXT, PRIMARY KEY(round,author))');
        run('INSERT INTO declarations VALUES(?,?,?)',round,author,direction);
      }
      return {id,round,author,...(panorama?{wave}:{}),declarations:previous,neighbors:neighbors(round)};
    });
  }
  function give({round,wave,author,title,sample,standby}){
    const result=giveMany({round,wave,author,items:[{title,sample}],standby});
    if(standby)return result;
    const {tags,...receipt}=result;
    return tags?{...receipt,tag:tags[0]}:receipt;
  }
  function giveMany({round,wave,author,items,standby=false}){
    nameOf(author);
    checkWave(wave);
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
      const batch=panorama?{wave}:{};
      if(closed()||turn.round!==round||turn.endedAt!=null||(panorama&&wave<turn.wave))
        return {id,round,...batch,status:'superseded'};
      if(wave!==turn.wave)throw new Error('未发出该批次');
      assertWorking(author,turn);
      // 旧场次按轮次和作者唯一，只续交单稿，保留原表与归档。
      if(works.length>1&&one(`SELECT 1 FROM pragma_index_list('items') idx
        JOIN pragma_index_info(idx.name) col WHERE idx."unique" AND col.name='author'`))
        throw new Error('旧场次仅支持单稿，请在新场次一次交多稿');
      const at=Date.now(),count=one('SELECT count(*) n FROM items WHERE round=?',round).n;
      const insert=db.prepare(panorama?'INSERT INTO items VALUES(?,?,?,?,?,?,?,?)':'INSERT INTO items VALUES(?,?,?,?,?,?,?)');
      const tags=works.map(({title,sample,signature},i)=>{
        const tag=round+'-'+(count+i+1);
        insert.run(round,tag,author,at,title,sample,signature,...(panorama?[wave]:[]));
        return tag;
      });
      run("UPDATE workers SET phase=?,at=? WHERE name=?",standby?'standby':'delivered',at,author);
      if(standby)return {waitingSince:at};
      return {id,round,...batch,tags,ms:at-turn.at,status:'delivered'};
    });
    return result.waitingSince===undefined?result:waitForTask(author,result.waitingSince);
  }
  function group({round,groups}){
    return tx(()=>{
      collecting(round);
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
  function waveState(round){
    if(!round)return {panorama,waves:[],unfinished:[],pins:[]};
    const waves=readWaves(round);
    const {wave,endedAt}=waves.at(-1);
    const unfinished=[...new Set(waves.flatMap(w=>w.unfinished??[]))];
    return {panorama,wave,phase:endedAt==null?'collecting':'sealed',waves,unfinished,pins:wavePins(waves),
      ...(wave>1?{focus:waves.at(-2).reason}:{})};
  }
  function collection(turn){
    const round=turn?.round??0;
    const items=all('SELECT * FROM items WHERE round=? ORDER BY rowid',round);
    const semanticGroups=readGroups(round);
    const index=new Map(items.map((item,i)=>[item.tag,i]));
    const groups=assignGroups(items.map(item=>({id:item.tag,hash:item.signature})),
      semanticGroups.map(members=>members.map(tag=>index.get(tag))));
    for(const item of items){
      item.ms=item.at-turn.at;
      item.group=groups[item.tag];
      delete item.signature;
    }
    return {items,semanticGroups,...(panorama?waveState(round):{})};
  }
  function publishedId(round){
    if(!hasTable('reports'))return null;
    return one('SELECT reportId FROM reports WHERE round=?',round)?.reportId??null;
  }
  function prepareReport(round,draft){
    if(!panorama)throw new Error('仅全景场次可发布报告');
    assertActive();
    const turn=latest();
    checkRound(round,turn?.round);
    if(turn.endedAt==null)throw new Error('本轮尚未封存');
    if(publishedId(round))throw new Error('本轮报告已发布');
    const {items,semanticGroups,waves,unfinished,pins}=collection(turn);
    const projection=buildPanorama({items,draft,unfinished,pins});
    return {turn,items,semanticGroups,waves,projection};
  }
  // 版本核对覆盖完整投影，包括 Markdown 中不展示的引文和归组依据。
  function previewIdFor(round,projection){
    return createHash('sha256').update(JSON.stringify({id,round,projection})).digest('hex');
  }
  function previewReport({round,draft}){
    return tx(()=>{
      const {items,projection}=prepareReport(round,draft);
      const {markdown}=projection;
      return {id,round,previewId:previewIdFor(round,projection),markdown,
        reading:previewReading(items,markdown),canDeliver:false};
    },true);
  }
  function publishReport(options){
    const checkPreview='previewId' in options;
    const {previewId,round,draft}=options;
    return tx(()=>{
      const {turn,items,semanticGroups,waves,projection}=prepareReport(round,draft);
      if(checkPreview&&previewId!==previewIdFor(round,projection))
        throw new Error('报告与预览不一致，请重新核对');
      const reportId=randomBytes(16).toString('hex'),publishedAt=Date.now();
      const {topic,input,source,at}=turn;
      const report={id,round,topic,input,source,at,reportId,publishedAt,ms:publishedAt-at,
        items,semanticGroups,waves,...projection};
      // 首次发布时才扩展旧全景库。交付许可只随成功提交返回，不写入快照。
      if(!hasTable('reports'))db.exec(`
        CREATE TABLE reports (round INTEGER PRIMARY KEY, reportId TEXT UNIQUE NOT NULL, snapshot TEXT NOT NULL);
        ALTER TABLE turns ADD COLUMN feedbackReportId TEXT;
      `);
      run('INSERT INTO reports VALUES(?,?,?)',round,reportId,JSON.stringify(report));
      return {...report,canDeliver:true};
    });
  }
  function getReport(round){
    if(!panorama)throw new Error('仅全景场次可回看报告');
    return tx(()=>{
      if(round===undefined)round=latest()?.round;
      if(!Number.isSafeInteger(round)||round<1)throw new Error('报告轮次无效');
      const row=hasTable('reports')&&one('SELECT snapshot FROM reports WHERE round=?',round);
      if(!row)throw new Error('该轮尚未发布报告');
      return {...JSON.parse(row.snapshot),canDeliver:false};
    },true);
  }
  function status(round){
    return tx(()=>{
      const head=latest(),top=head?.round??0,viewing=round??top;
      const turn=one('SELECT * FROM turns WHERE round=?',viewing);
      if(!turn&&(viewing!==0||top!==0))throw new Error('未找到该轮');
      const ended=closed();
      const cutoff=Date.now()-policy.nativeStandbyMs;
      // 封存可能先于候场者的下一次轮询，未领到该批的作者仍可接下一轮。
      const available=ended?[]:all(`SELECT name FROM workers WHERE phase='waiting'
        AND (last=? OR ?) AND at>? ORDER BY name`,head?.dispatch??0,Number(head?.endedAt!=null),cutoff).map(x=>x.name);
      const standby=ended?[]:all("SELECT name FROM workers WHERE phase='standby' AND at>? ORDER BY name",cutoff).map(x=>x.name);
      return {id,round:top,viewing,ended,available,standby,...collection(turn),declarations:declarations(viewing),
        ...(panorama?{reportId:publishedId(viewing)}:{}),
        ...(turn?.feedbackReportId?{feedbackReportId:turn.feedbackReportId}:{}),
        ...(turn?{input:turn.input,source:turn.source,topic:turn.topic,refs:JSON.parse(turn.refs),at:turn.at}:{})};
    },true);
  }
  async function wait(round,count=0,wave){
    if(!Number.isSafeInteger(round)||round<1||!Number.isSafeInteger(count)||count<0)
      throw new Error('等待的轮次或交稿数量无效');
    if(wave!==undefined)checkWave(wave);
    const until=Date.now()+policy.nativeFirstMs;
    while(true){
      const state=status(round);
      wave??=state.wave;
      if(state.ended||state.round!==round||state.phase==='sealed'||state.wave!==wave||
        state.items.length>count||Date.now()>=until)return state;
      await delay(policy.nativePollMs);
    }
  }
  function end(){
    return tx(()=>{
      if(!closed()){
        const at=Date.now(),turn=latest();
        if(panorama&&turn&&turn.endedAt==null)closeWave(turn,at,{action:'ended',reason:'场次结束'});
        run('INSERT INTO closed VALUES(?)',at);
      }
      return {id,status:'ended'};
    });
  }
  return {post,take,declare,give,giveMany,checkpoint,group,previewReport,publishReport,getReport,status,wait,end,close:()=>db.close()};
}
