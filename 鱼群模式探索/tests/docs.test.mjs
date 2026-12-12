import test from 'node:test';
import assert from 'node:assert/strict';
import {existsSync,readdirSync,readFileSync} from 'node:fs';
import {dirname,join,resolve} from 'node:path';
import {fileURLToPath} from 'node:url';

const root=fileURLToPath(new URL('../',import.meta.url));
const markdown=dir=>readdirSync(join(root,dir),{recursive:true})
  .filter(path=>path.endsWith('.md')).map(path=>join(dir,path));
test('决策目录与声明状态一致，记录真实取舍',()=>{
  for(const path of markdown('.agents/notes')){
    if(path==='.agents/notes/README.md')continue;
    const [,,status,kind,file]=path.split('/');
    assert.ok(['implemented','proposed','rejected','archived'].includes(status),path);
    if(status==='archived')continue;
    assert.ok(['architecture','testing','feature','process','simplification','bug-fix'].includes(kind),path);
    assert.match(file,/^\d{4}-\d\d-\d\d-[a-z0-9-]+\.md$/,path);
    const body=readFileSync(join(root,path),'utf8');
    assert.equal(body.split('\n')[2].split(' — ')[0],'Status: '+status,path);
    for(const section of ['Problem','Alternatives considered',status==='implemented'?'Decision':'Proposal'])
      assert.ok(body.includes('\n## '+section+'\n'),path+' '+section);
    if(status==='implemented')assert.ok(body.includes('\n## Consequences\n'),path);
  }
});
test('试用、回看和决策文档的本地链接均可达',()=>{
  for(const path of ['README.md','AGENTS.md',...markdown('docs'),...markdown('.agents')]){
    if(path.startsWith('.agents/notes/archived/'))continue;
    const body=readFileSync(join(root,path),'utf8');
    for(const [,url] of body.matchAll(/\]\(([^)]+)\)/g)){
      if(/^(?:https?:|mailto:|#)/.test(url))continue;
      const full=resolve(root,dirname(path),url.split('#')[0]);
      assert.ok(existsSync(full),path+' → '+url);
    }
  }
});
