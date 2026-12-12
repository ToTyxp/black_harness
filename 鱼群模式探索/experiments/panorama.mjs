import {createRequire} from 'node:module';
import {mmrLambda} from './panorama-settings.mjs';

function text(value,field){
  if(typeof value!=='string'||!value.trim())throw new Error(field+' 须为非空文本');
  return value;
}
function fields(value,allowed,label='草稿'){
  if(!value||typeof value!=='object'||Array.isArray(value))throw new Error(label+'及其条目须为对象');
  for(const key of Object.keys(value)){
    if(!allowed.includes(key))throw new Error('未知'+label+'字段 '+key);
  }
}
function score(value,field){
  if(!Number.isFinite(value)||value<0||value>1)throw new Error(field+' 须为 0 到 1 的有限数');
  return value;
}

const invisible=/[\p{Cc}\p{Cf}\p{Cs}\p{Zl}\p{Zp}\p{Default_Ignorable_Code_Point}\u2800]/u;
// 普通会话和没有保护句的报告无需加载解析器。
const require=createRequire(import.meta.url);
function visibility(){
  return require('./panorama-visibility.mjs');
}

export function validatePins(pins,tags,previous=[]){
  if(!Array.isArray(pins))throw new Error('pins 须为数组');
  const available=new Set(tags);
  for(const {tag} of previous)available.delete(tag);
  return Array.from(pins,pin=>{
    fields(pin,['tag','text'],'保护句');
    const {tag,text:phrase}=pin;
    if(!available.delete(tag))throw new Error('保护句来源无效或重复 '+tag);
    if(typeof phrase!=='string'||invisible.test(phrase)||!/[\p{L}\p{N}\p{P}\p{S}]/u.test(phrase)||
       !visibility().plainPhrase(phrase))throw new Error('保护句须为可见短句 '+tag);
    return {tag,text:phrase};
  });
}

function rank(directions,similarities){
  const neighbors=new Map(directions.map(d=>[d.refs[0],new Map()]));
  if(!Array.isArray(similarities))throw new Error('similarities 须为数组');
  for(const pair of similarities){
    if(!Array.isArray(pair)||pair.length!==3)throw new Error('相似度须含两个方向首编号与分数');
    const [a,b,value]=pair;
    if(!neighbors.has(a)||!neighbors.has(b)||a===b||neighbors.get(a).has(b))
      throw new Error('相似度方向无效或重复');
    score(value,'相似度');
    neighbors.get(a).set(b,value);
    neighbors.get(b).set(a,value);
  }

  // 候选按最早原件排列。同分保留先到者，每轮仅增量更新最大相似度。
  const remaining=new Map(directions.map(d=>[d,0]));
  const ordered=[];
  while(remaining.size){
    let best,highest=-Infinity;
    for(const [direction,max] of remaining){
      const value=mmrLambda*direction.relevance-(1-mmrLambda)*max;
      if(value>highest){
        best=direction;
        highest=value;
      }
    }
    ordered.push(best);
    remaining.delete(best);
    const row=neighbors.get(best.refs[0]);
    for(const [direction,max] of remaining){
      const similarity=row.get(direction.refs[0])??0;
      if(similarity>max)remaining.set(direction,similarity);
    }
  }
  return ordered;
}

function inline(value){
  return value.replace(/[\r\n\u2028\u2029]+/g,' ').replace(/[\\|]/g,'\\$&');
}
function render({title,coverage,judgment,directions,highlight,tension,media,unfinished,pins}){
  const ranges=[];
  let markdown=`### ${inline(title)} · ${coverage.total} 份探索，${directions.length} 种方向`;
  // 位置使用最终陈列串的 UTF-16 偏移，包含表格转义带来的长度变化。
  function evidence(value,refs){
    const start=markdown.length;
    markdown+=value;
    if(pins.length)ranges.push({start,end:markdown.length,refs});
  }
  markdown+='\n\n**主控判断**\n\n';
  evidence(judgment.text,judgment.refs);
  markdown+='\n\n| 方向 | 具体体验 | 原稿数 |\n|---|---|---:|';
  for(const d of directions){
    markdown+=`\n| ${inline(d.name)} | `;
    evidence(inline(d.example),d.refs);
    markdown+=` | ${d.refs.length} |`;
  }
  markdown+='\n\n**最值得注意的发现**\n\n';
  evidence(highlight.text,highlight.refs);
  markdown+='\n\n**仍未确定的分歧**\n\n';
  evidence(tension.text,tension.refs);
  if(media)markdown+='\n\n'+media.text;
  if(unfinished.length)markdown+=`\n\n另有 ${unfinished.length} 位作者未完成。`;
  if(pins.length)visibility().checkPins(markdown,ranges,pins);
  return markdown;
}

export function buildPanorama({items,draft,unfinished=[],pins=[]}){
  if(!Array.isArray(items)||!items.length)throw new Error('缺少本轮原件');
  const tags=new Set();
  for(const item of items){
    const tag=text(item?.tag,'tag');
    if(tags.has(tag))throw new Error('原件编号重复 '+tag);
    tags.add(tag);
    text(item.title,'原件标题');
    text(item.sample,'原件正文');
  }
  if(!Array.isArray(unfinished))throw new Error('unfinished 须为数组');
  for(const author of unfinished)text(author,'未完成作者');

  function references(refs){
    if(!Array.isArray(refs)||!refs.length)throw new Error('缺少原件引用');
    const seen=new Set();
    for(const tag of refs){
      if(!tags.has(tag)||seen.has(tag))throw new Error('原件引用无效或重复');
      seen.add(tag);
    }
    return [...refs];
  }
  function claim(value,field){
    fields(value,['text','refs']);
    return {text:text(value.text,field),refs:references(value.refs)};
  }

  fields(draft,['title','judgment','highlight','tension','directions','similarities','media']);
  const {title,judgment,highlight,tension,directions,similarities=[],media}=draft;
  if(!Array.isArray(directions)||!directions.length)throw new Error('缺少方向');
  const owner=new Map();
  for(const entry of directions){
    fields(entry,['name','example','basis','refs','relevance']);
    const direction={
      name:text(entry.name,'方向'),example:text(entry.example,'具体体验'),basis:text(entry.basis,'归组理由'),
      refs:references(entry.refs),relevance:score(entry.relevance,'相关性')
    };
    for(const tag of direction.refs){
      if(owner.has(tag))throw new Error('原件重复归组 '+tag);
      owner.set(tag,direction);
    }
  }
  if(owner.size!==tags.size)throw new Error('方向未覆盖全部原件');
  const ordered=new Set(items.map(item=>owner.get(item.tag)));
  const report={
    title:text(title,'标题'),judgment:claim(judgment,'主控判断'),
    highlight:claim(highlight,'发现'),tension:claim(tension,'分歧'),
    ...(media===undefined?{}:{media:claim(media,'媒体')}),
    directions:rank([...ordered],similarities),
    similarities:similarities.map(pair=>[...pair]),
    coverage:{total:items.length,tags:[...tags]},unfinished:[...unfinished],pins:validatePins(pins,tags)
  };
  return {...report,markdown:render(report)};
}
