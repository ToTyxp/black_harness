import {settings} from './settings.mjs';

// 只在新建全景场次时执行。workers.last 记录领取序号，直交按轮次，全景按跨轮递增的 dispatch。
export const waveSchema=`
  CREATE TABLE waves (dispatch INTEGER PRIMARY KEY, round INTEGER, wave INTEGER, at INTEGER,
    endedAt INTEGER, decision TEXT, UNIQUE(round,wave));
  ALTER TABLE items ADD COLUMN wave INTEGER;
  CREATE TABLE declarations (round INTEGER, author TEXT, text TEXT, wave INTEGER, PRIMARY KEY(round,wave,author));
`;

export function decideWave({seen,novel,action,reason},items,waves){
  if(!['expand','finish'].includes(action))throw new Error('批次决策无效');
  if(!Array.isArray(seen)||seen.length!==items.length||items.some((item,i)=>item.tag!==seen[i]))
    throw new Error('seen 与整轮到稿顺序不符，请重新核对');
  const wave=waves.at(-1).wave;
  const eligible=new Set(items.filter(item=>item.wave===wave).map(item=>item.tag));
  if(!Array.isArray(novel))throw new Error('novel 应为本批编号数组');
  for(const tag of novel)if(!eligible.delete(tag))throw new Error('novel 含非本批或重复编号');

  const decision={seen,novel,action,reason};
  if(action==='finish')return decision;
  const recent=[...waves.slice(0,-1),decision].slice(-settings.nativeEmptyWaves);
  let stopReason;
  if(recent.length===settings.nativeEmptyWaves&&recent.every(d=>!d.novel.length))
    stopReason='连续无新增方向达到上限';
  else if(wave>=1+settings.nativeMaxExtraWaves)stopReason='追加批次达到上限';
  return stopReason?{...decision,requestedAction:action,action:'finish',stopReason}:decision;
}
