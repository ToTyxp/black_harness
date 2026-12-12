import { createCodex, listCodexModels } from './cli/codex.mjs';
import { createAgy, listAgyModels } from './cli/agy.mjs';
import { mkdtempSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

export const providers = {
  codex:{create:createCodex,list:listCodexModels},
  agy:{create:createAgy,list:listAgyModels},
};

export async function startWorker(source, option, policy) {
  const cwd = mkdtempSync(join(tmpdir(), 'swarm-'+source+'-'));
  const worker = providers[source].create({...option,cwd,closeGraceMs:policy.closeGraceMs});
  let timer;
  try {
    await Promise.race([
      worker.start(),
      new Promise((_,reject)=>{timer=setTimeout(()=>reject(new Error('启动超时')),policy.bootMs)})
    ]);
    return worker;
  } catch(err) {
    await worker.close();
    throw err;
  } finally {clearTimeout(timer)}
}
