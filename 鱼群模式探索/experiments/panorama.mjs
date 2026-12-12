import {mmrLambda} from './panorama-settings.mjs';

function text(value,field){
  if(typeof value!=='string'||!value.trim())throw new Error(field+' 须为非空文本');
  return value;
}
function fields(value,allowed){
  if(!value||typeof value!=='object'||Array.isArray(value))throw new Error('草稿及其条目须为对象');
  for(const key of Object.keys(value)){
    if(!allowed.includes(key))throw new Error('未知草稿字段 '+key);
  }
}
function score(value,field){
  if(!Number.isFinite(value)||value<0||value>1)throw new Error(field+' 须为 0 到 1 的有限数');
  return value;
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
function render({title,coverage,judgment,directions,highlight,tension,media,unfinished}){
  const blocks=[
    `### ${inline(title)} · ${coverage.total} 份探索，${directions.length} 种方向`,
    '**主控判断**',judgment.text,
    ['| 方向 | 具体体验 | 原稿数 |','|---|---|---:|',
      ...directions.map(d=>`| ${inline(d.name)} | ${inline(d.example)} | ${d.refs.length} |`)].join('\n'),
    '**最值得注意的发现**',highlight.text,
    '**仍未确定的分歧**',tension.text
  ];
  if(media)blocks.push(media.text);
  if(unfinished.length)blocks.push(`另有 ${unfinished.length} 位作者未完成。`);
  return blocks.join('\n\n');
}

export function buildPanorama({items,draft,unfinished=[]}){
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
    coverage:{total:items.length,tags:[...tags]},unfinished:[...unfinished]
  };
  return {...report,markdown:render(report)};
}
