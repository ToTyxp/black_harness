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
// 只匹配已打开的容器。列表续行须达到该项的内容列，引用块则逐层重写 >。
function linePrefix(value,start,containers){
  const prefix=/[ \t]*(?:>[ \t]*|(?:[-+*]|\d{1,9}[.)])[ \t]+)*/y;
  prefix.lastIndex=start;
  const raw=prefix.exec(value)[0];
  let rest='',depth=0;
  for(const c of raw)rest+=c==='\t'?' '.repeat(4-rest.length%4):c;
  for(const indent of containers){
    const part=indent==='>'?/^ {0,3}> ?/.exec(rest)?.[0]:indent;
    if(!part||!rest.startsWith(part))break;
    rest=rest.slice(part.length);
    depth++;
  }
  return {rest,depth,end:prefix.lastIndex};
}
function definitionAt(value,start,containers){
  let {rest,depth,end}=linePrefix(value,start,containers);
  while(true){
    // 标记后超过四格时只有首格属于列表，其余缩进属于代码。
    const marker=/^ {0,3}(> ?|(?:[-+*]|\d{1,9}[.)])(?: {1,4}(?! )| ))/.exec(rest);
    if(!marker)break;
    containers.length=depth;
    containers[depth++]=marker[1].startsWith('>')?'>':' '.repeat(marker[0].length);
    rest=rest.slice(marker[0].length);
  }
  if(!value[end]||/[\r\n\u2028\u2029]/.test(value[end])){
    // 空行保留列表缩进，但没有续写的引用块及其内层列表到此结束。
    const closed=containers.indexOf('>',depth);
    if(closed!==-1)containers.length=closed;
    return;
  }
  containers.length=depth;
  if(!/^ {0,3}$/.test(rest))return;
  const label=/\[((?:\\.|[^[\]\\])+)\]:/y;
  label.lastIndex=end;
  const match=label.exec(value);
  if(match)return {label:match[1],end:label.lastIndex};
}
function labelKey(label){
  return label.trim().replace(/\s+/g,' ').toLowerCase();
}
// [说明][] 用前一对方括号中的文字查找定义。未解析的 [] 仍可能是下一段链接的文字。
function collapsedLabel(value,end){
  const previous=/(?<=(?<!\\)(?:\\\\)*\[((?:\\.|[^[\]\\])+))/y;
  previous.lastIndex=end;
  return previous.exec(value)?.[1];
}
function reference(value,start,labels){
  const pattern=/\[((?:\\.|[^[\]\\])*)\]/y;
  pattern.lastIndex=start;
  const match=pattern.exec(value);
  if(!match)return;
  const key=match[1]||collapsedLabel(value,start-1);
  return {end:pattern.lastIndex,defined:key&&labels?.has(labelKey(key))};
}
// 地址和标题可各自另起一行。遇到容器结束或新标记时，留给下一行独立解析。
function definitionPart(value,start,containers){
  const gap=/[ \t]*(\r\n?|\n)?/y;
  gap.lastIndex=start;
  const [,next]=gap.exec(value);
  if(!next)return gap.lastIndex;
  const {rest,depth,end}=linePrefix(value,gap.lastIndex,containers);
  return depth===containers.length&&/^ *$/.test(rest)?end:start;
}
function lineEnd(value,i){
  const tail=/[ \t]*(?:[\r\n]|$)/y;
  tail.lastIndex=i;
  return tail.test(value);
}
// 只在定义的地址位置优先读取尖括号地址。真实注释和不完整的地址仍交给 HTML 扫描。
function destinationEnd(value,start){
  const target=/(?!<!--|&lt;!--)(?:<(?:\\.|[^<>\\\r\n\0])*>|[^\s<>\0]+)/iy;
  target.lastIndex=start;
  if(!target.test(value))return start;
  const end=target.lastIndex;
  if(value[start]==='<')return end;
  let depth=0;
  for(let i=start;i<end;i++){
    if(value[i]==='\\')i++;
    else if(value[i]==='(')depth++;
    else if(value[i]===')'&&--depth<0)return start;
  }
  return depth?start:end;
}
// 地址与可选标题完整占行才登记。无效定义中的标签形地址仍按 HTML 处理。
function readDefinition(value,def,containers,state,definitions){
  const start=definitionPart(value,def.end,containers);
  const end=destinationEnd(value,start);
  if(end===start)return start;
  const fallback=value[start]==='<'?start:end;
  let i=end;
  const title=definitionPart(value,end,containers),quote=value[title];
  if(title>end&&(quote==='"'||quote==="'"||quote==='(')){
    const close=quote==='('?')':quote;
    i=title+1;
    while(i<value.length&&value[i]!==close){
      const c=value[i++];
      if(quote==='('&&c==='(')return fallback;
      if(c==='\\'&&i<value.length&&!/[\r\n]/.test(value[i]))i++;
      if(c==='\r'||c==='\n'){
        const next=definitionPart(value,i-1,containers);
        if(next<i||lineEnd(value,next))return fallback;
        i=next;
      }
    }
    if(i>=value.length){
      // 未闭合的标题跨字段继续隐藏，不能借下一字段补全定义。
      state.link={close,depth:1};
      return i;
    }
    i++;
  }
  if(!lineEnd(value,i))return fallback;
  definitions?.add(labelKey(def.label));
  return i;
}
function markupState(state,token,closing,name){
  const tag=name?.toLowerCase();
  if(token==='<!--')state.end=/-->/g;
  else if(!tag)state.escaped=true;
  else if(closing){
    if(tag===state.containers.at(-1))state.containers.pop();
  }else if(tag==='script')state.end=/<\/script\s*>/gi;
  else if(tag==='style')state.end=/<\/style\s*>/gi;
  else if(tag==='template'||tag===state.containers.at(-1)||/\shidden(?=[\s=>])/i.test(token))
    state.containers.push(tag);
}
// 用保护句中禁止的字符隔开隐藏片段，避免两侧拼成一句。
function visibleText(value,state={containers:[]},paragraph=false){
  const markup=/<!--|&lt;!--|--&gt;|<(\/?)([a-z][\w-]*)(?:\s[^>]*)?\/?>/iy;
  const opener=/(!\[|\]\[|\]\()|\r\n?|[\n\u2028\u2029]|[^!\]<&\r\n\u2028\u2029-]+|./y;
  const containers=[];
  let visible='',i=0,maskedUntil=0;
  while(i<value.length){
    if(state.end){
      state.end.lastIndex=i;
      if(!state.end.test(value))break;
      i=state.end.lastIndex;
      state.end=null;
      visible+='\0';
      continue;
    }
    const hidden=state.escaped||state.containers.length;
    markup.lastIndex=i;
    const token=markup.exec(value);
    if(token){
      i=markup.lastIndex;
      if(token[0].toLowerCase()==='--&gt;'){
        if(!hidden&&!state.link)visible+=token[0];
        state.escaped=false;
      }else{
        visible+='\0';
        markupState(state,...token);
      }
      continue;
    }
    if(hidden||i<maskedUntil){i++;continue}
    if(!state.link){
      const def=(i===0||/[\r\n\u2028\u2029]/.test(value[i-1]))&&definitionAt(value,i,containers);
      if(def){
        visible+='\0';
        // 只有独立段落能定义引用。标题和表格仍排除疑似定义的文字，但逐个扫描其中的 HTML。
        maskedUntil=readDefinition(value,def,containers,state,paragraph?state.definitions:undefined);
        if(paragraph)i=maskedUntil;
      }else{
        opener.lastIndex=i;
        const match=opener.exec(value);
        i=opener.lastIndex;
        if(!match[1]){
          visible+=match[0];
          continue;
        }
        visible+='\0';
        const open=match[0][1];
        if(match[0]===']['){
          const ref=reference(value,i-1,state.labels);
          if(ref?.defined){
            // 已解析的标签不能再作下一段文字，紧跟的括号地址仍须隐藏。
            i=ref.end;
            if(value[i]==='(')i--;
            continue;
          }
          // 未解析的标签仅在自身能作行内或引用式链接文字时可见。
          if(ref&&(value[ref.end]==='('||reference(value,ref.end,state.labels)?.defined))continue;
        }
        state.link={open,close:open==='('?')':']',depth:1};
      }
      continue;
    }
    const link=state.link,c=value[i++];
    // 目的地址允许嵌套括号。转义字符、尖括号地址和引号内的右括号不闭合链接。
    if(c==='\\'&&!/[\r\n]/.test(value[i])){i++;continue}
    if(link.quote){
      if(c===link.quote)link.quote=null;
    }else if(link.open==='('&&c==='<')link.quote='>';
    else if(link.open==='('&&(c==='"'||c==="'")&&/\s/.test(value[i-2]))link.quote=c;
    else if(c===link.open)link.depth++;
    else if(c===link.close&&--link.depth===0){
      state.link=null;
      // 图片说明或未解析的方括号结束后，继续检查紧邻的地址或标签。
      if(link.open==='['&&(value[i]==='('||value[i]==='['))i--;
    }
  }
  return visible;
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
       visibleText(phrase)!==phrase)throw new Error('保护句须为可见短句 '+tag);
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
  const missing=new Map(pins.map(({tag,text})=>[tag,text]));
  const labels=new Set(),scan={containers:[],definitions:labels},checks=[];
  // 两遍均按陈列顺序跟踪跨字段隐藏区间。先从独立段落收集定义，再解析前向引用。
  function show(value,refs=[],paragraph=false){
    if(missing.size){
      visibleText(value,scan,paragraph);
      checks.push({value,refs,paragraph});
    }
    return value;
  }
  const blocks=[
    `### ${inline(show(title))} · ${coverage.total} 份探索，${directions.length} 种方向`,
    '**主控判断**',show(judgment.text,judgment.refs,true),
    ['| 方向 | 具体体验 | 原稿数 |','|---|---|---:|',
      ...directions.map(d=>`| ${inline(show(d.name))} | ${inline(show(d.example,d.refs))} | ${d.refs.length} |`)].join('\n'),
    '**最值得注意的发现**',show(highlight.text,highlight.refs,true),
    '**仍未确定的分歧**',show(tension.text,tension.refs,true)
  ];
  if(media)blocks.push(show(media.text,[],true));
  const state={containers:[],labels};
  for(const {value,refs,paragraph} of checks){
    if(!missing.size)break;
    const visible=visibleText(value,state,paragraph);
    for(const tag of refs){
      if(missing.has(tag)&&visible.includes(missing.get(tag)))missing.delete(tag);
    }
  }
  if(missing.size)throw new Error('报告缺少同源可见保护句 '+[...missing.keys()].join('、'));
  if(unfinished.length)blocks.push(`另有 ${unfinished.length} 位作者未完成。`);
  return blocks.join('\n\n');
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
