import test from 'node:test';
import assert from 'node:assert/strict';
import { chmodSync, cpSync, mkdirSync, renameSync, statSync, symlinkSync, unlinkSync, utimesSync } from 'node:fs';
import { Duplex } from 'node:stream';
import fs from 'node:fs/promises';
import net from 'node:net';
import { syncBuiltinESMExports } from 'node:module';
import { authenticate } from '../lock.mjs';
import { QueryError, assertTopologicalDag } from '../projection.mjs';
import { childPath, requestStatus, resolveRepository } from '../vault.mjs';
import { RETENTION_DAYS, VERIFY_TAIL_MAX_BYTES } from '../config.mjs';
import { basename, join } from 'node:path';
import { createHash } from 'node:crypto';
import { readJournal, readDetail, readPool, readRepos, readStatus, readTraceReplay, readTraceSnapshot,
  turnRepository, validDetail } from '../reader.mjs';
import { auditReplay } from '../cli.mjs';
import { fixture } from './fixture.mjs';
import { diagnose } from '../public/diagnose.mjs';
import { sessions } from '../public/timeline.mjs';


export const jsonl = rows => rows.map(row => JSON.stringify(row)).join('\n');

export function saveLead({ dir, save, repo, branch }, recipient, version = branch.contract_version) {
  const primary_key = createHash('sha256').update(repo + '\0' + branch.instance_id).digest('hex');
  save(join(dir, 'leads', primary_key), { primary_key, contract_version: version, recipient });
}

export function diagnostics(status, repo = status.checkout_paths[0], now = Date.now()) {
  const ref = { repo, repo_name: basename(repo), updated_at: new Date(now).toISOString() };
  const { repos } = sessions([{ ref, status }], null, now, now);
  assert.equal(repos.length, 1);
  return diagnose(repos);
}

export function assertDiagnostics(status, expected) {
  const alerts = diagnostics(status);
  assert.deepEqual(alerts.active.map(a => [a.code, a.reason, a.worker?.data.slice_id ?? null]).sort(), expected.sort());
  assert.deepEqual(alerts.closed, []);
}

export function assertGraphAlerts(snapshot, active, closed) {
  for (const [state, expected] of Object.entries({ active, closed })) {
    const actual = snapshot.alerts[state].map(alert => {
      const graph = snapshot.traces.find(g => g.trace_id === alert.trace_id);
      assert.ok(graph.nodes.some(n => n.id === alert.node_id), `missing alert node ${alert.node_id}`);
      assert.equal(alert.closed, state === 'closed');
      return [alert.code, alert.node_id];
    });
    assert.deepEqual(actual.sort(), expected.sort(), state);
  }
}

export function secondRepo({ dir, save }) {
  const repo = join(dir, 'other/repo');
  mkdirSync(join(repo, '.git/objects'), { recursive: true });
  mkdirSync(join(repo, '.git/refs'));
  save(join(repo, '.git/HEAD'), 'ref: refs/heads/main');
  return repo;
}

export function rollout({ dir, save, ts, repo }, session, turns) {
  const date = ts.slice(0, 10);
  const path = join(dir, 'codex-home/sessions', ...date.split('-'), `rollout-${date}T12-00-00-${session}.jsonl`);
  const event = (timestamp, payload) => ({ timestamp, type: 'event_msg', payload });
  save(path, jsonl([{ timestamp: ts, type: 'session_meta', payload: { id: session, cwd: repo, source: 'cli' } },
    ...turns.flatMap(([turn_id, message, timestamp = ts]) => [event(timestamp, { type: 'task_started', turn_id }),
      event(timestamp, { type: 'agent_message', turn_id, message }),
      event(timestamp, { type: 'task_complete', turn_id, last_agent_message: message })])]));
  return path;
}


export function agyResponse(repo, conversation_id, step, ts, input_tokens) {
  return { provider: 'agy', action: 'agy_response', ts, component: 'agy_hook',
    event_id: `response-${conversation_id}-${step}`, idempotency_key: `agy:${conversation_id}:${step}`,
    local_only: { repo, conversation_id }, metrics: { created_at: ts, input_tokens, output_tokens: 2 } };
}

export function toolReceipt(repo, workspace, conversation_id, preflight_event_id, ts) {
  return { component: 'runtime_hook', action: 'post_tool_bbx', ts, event_id: `hook-${preflight_event_id}`,
    preflight_event_id, exit_code: 0, local_only: { repo, workspace, conversation_id } };
}

export function agyCall(step_index, created_at, tool, result, params = {}, server = 'bbx') {
  const id = `call-${step_index}`;
  return [{ type: 'PLANNER_RESPONSE', created_at, step_index, content: 'private-response',
    tool_calls: [{ name: 'call_mcp_tool', id, arguments: JSON.stringify({ ServerName: server, ToolName: tool,
      Arguments: JSON.stringify(params) }) }] },
  { type: 'GENERIC', created_at, tool_call_id: id, content: JSON.stringify({ ...result, body: 'private-result' }) }];
}


export function savePlanRelay({ repo, root, dir, branch, journal, save, ts }) {
  const brain = join(dir, '.gemini/antigravity/brain');
  const plan = join(brain, 'author', 'implementation_plan.md');
  const created = Date.parse(branch.gate_evidence.created_at);
  const written = new Date(created - 2000).toISOString();
  const stopped = new Date(created - 1000).toISOString();
  save(join(root, 'instances/ui.json'), { ...branch, contract: { ...branch.contract, plan } });
  save(join(brain, 'author/.system_generated/logs/transcript.jsonl'), jsonl([
    { type: 'USER_INPUT', created_at: written, content: 'plan' },
    { type: 'PLANNER_RESPONSE', step_index: 1, created_at: written, content: 'draft' },
  ]));
  save(join(brain, 'successor/.system_generated/logs/transcript.jsonl'), jsonl([
    { type: 'USER_INPUT', created_at: ts, content: '/compact' },
    ...agyCall(1, ts, 'bbx_branch', { preflight_event_id: 'open', instance_id: branch.instance_id }, { repo, plan }),
  ]));
  save(journal, jsonl([agyResponse(repo, 'author', 1, written, 11),
    { component: 'runtime_hook', action: 'stop_check', event_id: 'stop', ts: stopped, exit_code: 0,
      idempotency_key: 'plan_sess_author', local_only: { repo, workspace: repo, conversation_id: 'author',
        raw_diag: join(brain, 'author') } },
    agyResponse(repo, 'successor', 1, ts, 23), toolReceipt(repo, repo, 'successor', 'open', ts)]));
  return { brain, plan, created, written, stopped };
}


export function mockEndpoint(t, dir) {
  const root = '/tmp/bbx-runner-observer-' + process.pid;
  const endpoint = join(root, 'pool.sock');
  const { lstat, realpath } = fs;
  t.mock.method(fs, 'lstat', async path => {
    const stat = await lstat(path === root ? dir : path === endpoint ? join(dir, 'pool.sock') : path);
    if (path === endpoint) stat.isSocket = () => true;
    return stat;
  });
  t.mock.method(fs, 'realpath', async path => path === root || path === endpoint
    ? (process.platform === 'darwin' ? '/private' : '') + path : realpath(path));
  syncBuiltinESMExports();
  t.after(() => {
    t.mock.restoreAll();
    syncBuiltinESMExports();
  });
  return endpoint;
}

