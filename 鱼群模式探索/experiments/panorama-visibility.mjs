import {unified} from 'unified';
import remarkParse from 'remark-parse';
import remarkGfm from 'remark-gfm';
import remarkRehype from 'remark-rehype';
import rehypeRaw from 'rehype-raw';

const parser=unified().use(remarkParse).use(remarkGfm)
  .use(remarkRehype,{allowDangerousHtml:true}).use(rehypeRaw);

export function plainPhrase(phrase){
  const {children}=parser.parse(phrase);
  return children.length===1&&children[0].type==='paragraph'&&
    children[0].children.every(node=>node.type==='text');
}

const excluded=new Set([
  'script','style','template','noscript','title','head','iframe','object','canvas','svg',
  'audio','video','picture','img','datalist','h1','h2','h3','h4','h5','h6'
]);
const inline=new Set([
  'em','strong','del','span','code','b','i','u','s','mark','small','sub','sup','ins','kbd','abbr'
]);
function hidden({tagName,properties}){
  const {style,ariaHidden}=properties;
  return excluded.has(tagName)||properties.hidden||String(ariaHidden).toLowerCase()==='true'||
    (tagName==='dialog'&&!properties.open)||
    /(?:^|;)\s*(?:display\s*:\s*none|(?:content-)?visibility\s*:\s*(?:hidden|collapse))\b/i.test(style)||
    /(?:^|;)\s*opacity\s*:\s*0(?:\.0+)?%?\s*(?:!important\s*)?(?:;|$)/i.test(style);
}

// 自动链接的文字就是地址，位置与链接重合或仅相差一对尖括号。
function address(node,markdown){
  if(node.tagName!=='a'||node.children.length!==1||node.children[0].type!=='text')return false;
  const start=node.position?.start?.offset;
  const label=node.children[0].position?.start?.offset;
  return start!==undefined&&(label===start||(markdown[start]==='<'&&label===start+1));
}

export function checkPins(markdown,ranges,pins){
  const document=parser.parse(markdown);
  const tree=parser.runSync(document,markdown);
  const missing=new Map(pins.map(({tag,text})=>[tag,text]));
  let field,visible='';
  function flush(){
    if(!field)return;
    for(const tag of field.refs){
      if(missing.has(tag)&&visible.includes(missing.get(tag)))missing.delete(tag);
    }
    field=undefined;
    visible='';
  }
  function sourceOf(node,parent){
    // 代码块的文本由 remark 生成，位置保留在 code 元素上。
    const position=node.position??(parent.tagName==='code'?parent.position:undefined);
    const start=position?.start?.offset;
    if(start===undefined)return;
    let end=position.end?.offset;
    // HTML 块尾文本可能合入生成的段间换行而丢失终点，用原始 HTML 块限定范围。
    if(end===undefined){
      const block=document.children.find(n=>n.type==='html'&&
        n.position.start.offset<=start&&start<n.position.end.offset);
      if(!block)return;
      end=block.position.end.offset;
    }
    if(start<end)return ranges.find(range=>range.start<=start&&end<=range.end);
  }
  function visit(node,parent){
    if(node.type==='text'){
      const source=sourceOf(node,parent);
      if(source!==field)flush();
      field=source;
      if(field)visible+=node.value;
      return;
    }
    if(node.type!=='element'||hidden(node)||address(node,markdown))return flush();
    // 行内格式允许原句连续，链接的地址、注释、媒体和块边界切断匹配。
    const boundary=!inline.has(node.tagName);
    if(boundary&&node.tagName!=='a')flush();
    if(node.tagName==='details'&&!node.properties.open){
      const summary=node.children.find(child=>child.tagName==='summary');
      if(summary)visit(summary,node);
    }else{
      for(const child of node.children)visit(child,node);
    }
    if(boundary)flush();
  }
  for(const child of tree.children)visit(child,tree);
  flush();
  if(missing.size)throw new Error('报告缺少同源可见保护句 '+[...missing.keys()].join('、'));
}
