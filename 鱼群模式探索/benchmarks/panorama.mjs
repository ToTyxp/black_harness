import {readFileSync} from 'node:fs';
import {resolve} from 'node:path';
import {fileURLToPath} from 'node:url';
import {buildPanorama} from '../experiments/panorama.mjs';
import {previewReading,bodyLength,compressionOf} from '../experiments/panorama-reading.mjs';

// 对照组只标记同组关系，代表作取原件中先到的一份。
function deduplicate(items,groups){
  if(!Array.isArray(groups))throw new Error('缺少独立对照分组 groups');
  const available=new Set(items.map(item=>item.tag));
  const membership=new Map();
  for(const group of groups){
    if(!Array.isArray(group)||!group.length)throw new Error('对照组须为非空数组');
    for(const tag of group){
      if(!available.delete(tag))throw new Error('对照组编号无效或重复');
      membership.set(tag,group);
    }
  }
  const seen=new Set();
  return items.filter(({tag})=>{
    const group=membership.get(tag);
    if(!group)return true;
    if(seen.has(group))return false;
    seen.add(group);
    return true;
  });
}

function caseReading(items,kept,markdown){
  const {individual,panorama,compression}=previewReading(items,markdown);
  return {individual,deduplicated:bodyLength(kept),panorama,compression};
}
function totalReading(individual,deduplicated,panorama){
  return {individual,deduplicated,panorama,compression:compressionOf(individual,panorama)};
}
function coverage(total,traceable){
  return {total,traceable,rate:traceable/total};
}

function measure({id,items,draft,groups,critical,pins}){
  if(!Number.isFinite(id)&&(typeof id!=='string'||!id.trim()))throw new Error('题目 id 无效');
  const report=buildPanorama({items,draft,pins});
  const kept=deduplicate(items,groups);
  const displayed=new Map();
  for(const [index,direction] of report.directions.entries()){
    for(const tag of direction.refs)displayed.set(tag,{direction:direction.name,position:index+1});
  }
  const tags=items.map(item=>item.tag).filter(tag=>displayed.has(tag));
  if(!Array.isArray(critical)||new Set(critical).size!==critical.length)
    throw new Error('critical 须为无重复编号的数组');
  return {
    id,...report,
    reading:caseReading(items,kept,report.markdown),
    deduplicatedTags:kept.map(item=>item.tag),
    coverage:{...coverage(items.length,tags.length),tags},
    critical:critical.map(tag=>{
      if(!displayed.has(tag))throw new Error('未知的关键来源编号');
      return {tag,...displayed.get(tag)};
    })
  };
}

export function metrics(input){
  if(!Array.isArray(input)||!input.length)throw new Error('须提供非空题目数组');
  const cases=input.map(measure);
  const sum=(section,key)=>cases.reduce((n,row)=>n+row[section][key],0);
  const total={
    reading:totalReading(sum('reading','individual'),sum('reading','deduplicated'),sum('reading','panorama')),
    coverage:coverage(sum('coverage','total'),sum('coverage','traceable')),
    critical:cases.flatMap(row=>row.critical.map(source=>({id:row.id,...source})))
  };
  return {cases,total,semanticFidelity:'编号只用于回溯，语义保真度需独立模型评审。'};
}

if(process.argv[1]&&resolve(process.argv[1])===fileURLToPath(import.meta.url)){
  const [file,...extra]=process.argv.slice(2);
  if(!file||extra.length)throw new Error('用法：node 鱼群模式探索/benchmarks/panorama.mjs FILE 或 -');
  const input=JSON.parse(readFileSync(file==='-'?0:file,'utf8'));
  console.log(JSON.stringify(metrics(input),null,2));
}
