import {readFileSync} from 'node:fs';
import {resolve} from 'node:path';
import {fileURLToPath} from 'node:url';

// Independent model judgement on frozen cases. It is not a user's preference.
const blind=[[[0,3]],[[1,3]],[[0,1]],[[0,1,3]],[[2,3]],[[0,1,2,3]],[],[[0,1]],[[0,1]],[[1,3]]];

// Frozen outputs for the two prompt comparisons. Current live calls are scored separately.
const measured={"strict":[[],[],[],[],[],[[0,2,3]],[],[[0,1]],[],[[1,3]]],"action":[[[0,3]],[[1,3]],[[0,1]],[[0,1,3]],[[0,1],[2,3]],[[0,1,2,3]],[],[[0,1]],[[0,1]],[[1,3]]]};

export function comparePairs(answers,reference=blind){
  if(answers.length!==reference.length)throw new Error('样本数不符');
  const together=(groups,i,j)=>groups.some(g=>g.includes(i)&&g.includes(j));
  const score={same:0,wrongMerge:0,missed:0,different:0};
  for(const [ix,r] of reference.entries()){
    for(let i=0;i<4;i++)for(let j=i+1;j<4;j++){
      const actual=together(answers[ix],i,j);
      const expected=together(r,i,j);
      if(actual && expected)score.same++;
      else if(actual)score.wrongMerge++;
      else if(expected)score.missed++;
      else score.different++;
    }
  }
  return score;
}
if(process.argv[1]&&resolve(process.argv[1])===fileURLToPath(import.meta.url)){
  const before=JSON.parse(readFileSync(new URL('./curation-fixtures.json',import.meta.url)));
  console.log('initial',comparePairs(before.map(f=>f.observed)));
  for(const [name,groups] of Object.entries(measured))console.log(name,comparePairs(groups));
  for(const path of process.argv.slice(2)){
    const rows=readFileSync(path,'utf8').trim().split('\n').map(line=>JSON.parse(line));
    if(rows.some((r,i)=>r.ix!==i||!r.groups))throw new Error('缺少评判，不能计入成绩');
    console.log(path,comparePairs(rows.map(r=>r.groups)));
  }
}
