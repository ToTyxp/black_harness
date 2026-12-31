import test from 'node:test';
import assert from 'node:assert/strict';
import { join } from 'node:path';
import { fixture } from './fixture.mjs';
import { ingestAgySteps } from '../traces.mjs';
import { correlateFacts } from '../correlator.mjs';

async function ingest({ dir, save, repo, ts }, id, call, result, receipts = new Map()) {
  const rows = [
    { type: 'USER_INPUT', created_at: ts, content: 'inspect' },
    { type: 'PLANNER_RESPONSE', created_at: ts, step_index: 1, tool_calls: [{ id: 'c1', ...call }] },
    { type: 'GENERIC', tool_call_id: 'c1', ...result },
  ];
  save(join(dir, '.gemini/antigravity/brain', id, '.system_generated/logs/transcript.jsonl'),
    rows.map(row => JSON.stringify(row)).join('\n'));
  return ingestAgySteps(id, { repo, singleRepo: true, stepRepos: new Map([[1, repo]]), receipts });
}

test('literal status consumes branch values without changing repository identity', async t => {
  const env = fixture(t);
  const repo = `"${env.repo}"`;
  const cases = [
    [`${repo} --history`, true],
    [`${repo} --branch feat/ui --history`, true],
    [`--branch=ui ${repo}`, true],
    [`${repo} run1 slice1 --history`, true],
    [`${repo} --branch`, false],
    [`${repo} --branch=`, false],
    [`${repo} --branch --history`, false],
    [`${repo} --branch ../ui`, false],
    [`${repo} --branch ui --branch other`, false],
    [`${repo} --branch ui run1`, false],
    [`${repo} --probe --branch ui`, false],
    [`${repo} --branch=ui --stats`, false],
    [`${repo} --history=true`, false],
  ];
  for (const [i, [args, valid]] of cases.entries()) {
    const facts = await ingest(env, `status-${i}`, {
      name: 'run_command', arguments: { CommandLine: `bbx status ${args}` },
    }, { content: 'private output' });
    const step = facts.find(f => f.kind === 'agy_step_meta' && f.payload.tool_name === 'bbx_status');
    assert.equal(Boolean(step), valid, args);
    if (valid) {
      assert.equal(step.payload.repo, env.repo);
      assert.doesNotMatch(JSON.stringify(step), /CommandLine|private output/);
    }
  }
});

const sha = 'd'.repeat(40);
const incomplete = {
  ok: false, truncated: true, evidence_incomplete: true, verdict: 'ISSUES_FOUND', intent_aligned: false,
  preflight_event_id: 'evt-review', instance_id: 'i', round: 1, contract_version: 1, reviewed_sha: sha,
};

function reviewSteps(env, id, payload) {
  return ingest(env, id, {
    name: 'call_mcp_tool', arguments: JSON.stringify({ ServerName: 'bbx-runtime_bbx', ToolName: 'bbx_review',
      Arguments: JSON.stringify({ repo: env.repo, branch: 'feat/ui' }) }),
  }, { status: 'ERROR', isError: true, error: JSON.stringify(payload) }, new Map([['evt-review', true]]));
}

test('failed review verdicts require both boolean truncation flags and ISSUES_FOUND', async t => {
  const env = fixture(t);
  const invalid = [{ truncated: undefined }, { evidence_incomplete: false }, { truncated: 1 },
    { evidence_incomplete: 'true' }, { verdict: 'PASS', intent_aligned: true }, { intent_aligned: 0 }];
  for (const [i, patch] of invalid.entries()) {
    const facts = await reviewSteps(env, `invalid-${i}`, { ...incomplete, ...patch });
    assert.equal(facts.some(f => f.kind === 'agy_step_meta' && f.payload.preflight_event_id === 'evt-review'),
      false, JSON.stringify(patch));
  }
});

test('incomplete issues retain error state and bind only to the matching completed review', async t => {
  const env = fixture(t);
  const { repo, ts } = env;
  const conv_id = 'review-limit';
  const transcript = await reviewSteps(env, conv_id, incomplete);
  const step = transcript.find(f => f.kind === 'agy_step_meta' && f.payload.tool_name === 'bbx_review');
  assert.ok(step);
  for (const [key, value] of Object.entries({ ...incomplete, isError: true })) assert.equal(step.payload[key], value, key);
  const archive = { round: 1, contract_version: 1, reviewed_sha: sha, verdict: 'ISSUES_FOUND',
    intent_aligned: false, started_at: ts, ended_at: ts };
  const correlate = (patch = {}, review = archive, action = 'turn_complete') => correlateFacts({ repo, facts: [
    ...transcript.map(f => f === step ? { ...f, payload: { ...f.payload, ...patch } } : f),
    { kind: 'occ_instance', source: 'occ', fact_id: 'inst', repo, ts, payload: {
      instance_id: 'i', created_at: ts, target_ref: 'refs/heads/feat/ui', contract_version: 1, reviews: [review] } },
    { kind: 'ledger_turn', source: 'ledger', fact_id: 'turn', repo, ts, payload: {
      event_id: 'evt-review', preflight_event_id: 'evt-review', provider: 'codex', action, turn_started: true,
      session_id: 'session', turn_id: 'review-turn', instance_id: 'i', branch: 'feat/ui',
      metrics: { policy_id: 'guard:rpc_roles.review.cow', input_tokens: 40, output_tokens: 10 } } },
    { kind: 'ledger_agy_step', source: 'ledger', fact_id: 'step', repo, ts, payload: {
      event_id: 'e1', provider: 'agy', action: 'agy_response', conv_id, step_index: 1, step_ts: ts,
      metrics: { input_tokens: 15 } } },
  ] });
  const linked = correlate();
  assert.deepEqual(linked.steps.map(s => s.trace_id), ['tree:i']);
  assert.deepEqual(linked.grants.agy.get(conv_id).allowedSteps, new Set([1]));
  const pass = { ...archive, verdict: 'PASS', intent_aligned: true };
  for (const rejected of [correlate({ truncated: false }), correlate({ evidence_incomplete: 1 }),
    correlate({ round: 2 }), correlate({ reviewed_sha: 'a'.repeat(40) }), correlate({}, pass),
    correlate({ verdict: 'PASS', intent_aligned: true }, pass), correlate({}, archive, 'turn_failed')]) {
    assert.ok(!rejected.grants.agy.get(conv_id)?.allowedSteps.has(1));
    assert.ok(!rejected.steps.some(s => s.trace_id === 'tree:i'));
  }
});
