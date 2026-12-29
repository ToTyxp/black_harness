import { mkdirSync, mkdtempSync, realpathSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';

export function fixture(t) {
  const dir = realpathSync(mkdtempSync(join(tmpdir(), 'obs-')));
  for (const [key, value] of Object.entries({ HOME: dir, BBX_CONFIG_DIR: dir, BBX_CACHE_DIR: dir, BBX_LOG_DIR: join(dir, 'logs') })) {
    const original = process.env[key];
    process.env[key] = value;
    t.after(() => {
      if (original == null) delete process.env[key];
      else process.env[key] = original;
    });
  }
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const repo = join(dir, 'repo');
  const root = join(repo, '.git/bbx');
  mkdirSync(root, { recursive: true });
  mkdirSync(join(repo, '.git/objects'));
  mkdirSync(join(repo, '.git/refs'));
  save(join(repo, '.git/HEAD'), 'ref: refs/heads/main');
  const ts = new Date().toISOString();
  const journal = join(dir, 'logs/events', ts.slice(0, 10) + '.jsonl');
  function save(path, value) {
    mkdirSync(dirname(path), { recursive: true });
    writeFileSync(path, (typeof value === 'string' ? value : JSON.stringify(value)) + '\n', { mode: 0o600 });
  }
  const event = { event_id: 'e', ts, action: 'turn_complete', component: 'codex_runner',
    local_only: { repo, workspace: repo, raw_diag: 'secret' }, duration_ms: 500,
    metrics: { policy_id: 'guard:rpc_roles.exec.cow', session_id: 'thread', branch: 'feat/ui',
      subagent_spawns: 2, approval_red: 1, denial_rules: ['guard:rpc.escalation_denied'] } };
  save(journal, event);
  const branch = { target_ref: 'refs/heads/feat/ui', instance_id: 'current', contract_version: 1,
    gate_evidence: { instance_id: 'current', created_at: new Date(Date.now() - 60000).toISOString() },
    contract: { base_ref: 'refs/heads/main' } };
  save(join(root, 'instances/ui.json'), branch);
  return { dir, root, repo, ts, journal, save, event, branch };
}
