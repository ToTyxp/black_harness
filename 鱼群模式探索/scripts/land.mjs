import { execFileSync } from 'node:child_process';
import { existsSync, lstatSync, realpathSync } from 'node:fs';
import { join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const workspace = fileURLToPath(new URL('../',import.meta.url));
function isWorkspaceDelivery(file) {
  return /^(?:(?:benchmarks|docs|experiments|scripts|tests|\.agents\/notes)\/.+|README\.md|AGENTS\.md|package(?:-lock)?\.json)$/u.test(file)
    || file==='.agents/skills/swarm-ideas/SKILL.md'
    || file==='.agents/skills/swarm-ideas/agents/openai.yaml';
}
export function validateUnit(branch, prefix, title, paths) {
  if (!/^codex\/swarm-[a-z0-9-]+$/.test(branch) || prefix !== '鱼群模式探索/')
    throw new Error('只在鱼群本地开发分支集成');
  if (!/^[a-z]+\(swarm\):[^\r\n]+$/u.test(title) || !paths.length)
    throw new Error('须给出单项提交标题和具体文件');
  for(const file of paths) {
    if (!isWorkspaceDelivery(file)
        || file.split('/').some(p=>!p||p==='.'||p==='..'||p==='.git')
        || /[\r\n:*?\[\]\\]/u.test(file))
      throw new Error('文件不在鱼群交付范围');
    const full=join(workspace,file);
    if (existsSync(full) && (!lstatSync(full).isFile() || realpathSync(full)!==full || lstatSync(full).size>2*1024*1024))
      throw new Error('只接收普通小文件');
  }
}
if(process.argv[1] && resolve(process.argv[1])===fileURLToPath(import.meta.url)){
  const git=(...args)=>execFileSync('git',['--literal-pathspecs',...args],{cwd:workspace,encoding:'utf8'}).trim();
  const [title,...paths]=process.argv.slice(2);
  validateUnit(git('branch','--show-current'),git('rev-parse','--show-prefix'),title,paths);
  if(git('diff','--cached','--name-only','--',...paths)) throw new Error('交付路径已有暂存内容，先保留现场');
  git('add','--',...paths);
  git('diff','--cached','--check','--',...paths);
  console.log(git('commit','--only','-m',title,'--',...paths).split('\n')[0]);
}
