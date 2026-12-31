"""Exercise Python receipt frames through Observer and the PostToolUse ledger."""

import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from assembly.runtime_hook import handle_post_tool_use
from boxes.fact_ledger import FactLedger
from contracts.cli.receipt_contract import MCP_OUTPUT_LIMIT_BYTES, encode_cli_receipt


OBSERVER_TESTS = Path(__file__).resolve().parents[2] / 'bbx-observer' / 'tests'
REVIEW = {
    'ok': True, 'verdict': 'ISSUES_FOUND', 'intent_aligned': False,
    'instance_id': 'i', 'round': 1, 'contract_version': 1,
    'reviewed_sha': 'd' * 40, 'preflight_event_id': 'evt-review',
}


NODE_EXAM = r"""
import test from 'node:test';
import assert from 'node:assert/strict';
import { join } from 'node:path';
import { fixture } from './fixture.mjs';
import { ingestAgySteps } from '../traces.mjs';
import { correlateFacts } from '../correlator.mjs';
import { reduceTraceGraphs } from '../reducer.mjs';

process.stdin.setEncoding('utf8');
let input = '';
for await (const chunk of process.stdin) input += chunk;
const frames = JSON.parse(input);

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

test('status flags preserve repository identity and keep receipt content private', async t => {
  const env = fixture(t);
  const repo = `"${env.repo}"`;
  const cases = [
    [`${repo} --branch feat/ui`, frames.branch, true],
    [`--branch=feat/ui ${repo} --history`, frames.history, true],
    [`${repo} --history`, frames.history, true],
    [`${repo} --branch --history`, frames.history, false],
    [`${repo} run1 --branch feat/ui`, frames.branch, false],
  ];
  for (const [index, [args, frame, valid]] of cases.entries()) {
    const facts = await ingest(env, `status-${index}`, {
      name: 'run_command', arguments: { CommandLine: `bbx status ${args}` },
    }, { content: `Command exited with code 0.\nCommand output:\n${frame}` });
    const steps = facts.filter(f => f.kind === 'agy_step_meta' && f.payload.tool_name === 'bbx_status');
    assert.equal(steps.length, Number(valid), args);
    if (valid) {
      assert.equal(steps[0].payload.repo, env.repo);
      assert.doesNotMatch(JSON.stringify(steps[0]), /CommandLine|private-goal/);
    }
  }
});

test('incomplete review grants step attribution without granting merge evidence', async t => {
  const env = fixture(t);
  const { repo, ts } = env;
  const conv_id = 'review-limit';
  const transcript = await ingest(env, conv_id, {
    name: 'call_mcp_tool', arguments: JSON.stringify({ ServerName: 'bbx-runtime_bbx', ToolName: 'bbx_review',
      Arguments: JSON.stringify({ repo, branch: 'feat/ui' }) }),
  }, { status: 'ERROR', isError: true, error: frames.review }, new Map([['evt-review', true]]));
  const step = transcript.find(f => f.kind === 'agy_step_meta' && f.payload.tool_name === 'bbx_review');
  assert.ok(step);
  const archive = { round: 1, contract_version: 1, reviewed_sha: 'd'.repeat(40), verdict: 'ISSUES_FOUND',
    intent_aligned: false, started_at: ts, ended_at: ts };
  const expected = { ok: false, isError: true, truncated: true, evidence_incomplete: true,
    preflight_event_id: 'evt-review', instance_id: 'i', round: archive.round,
    contract_version: archive.contract_version, reviewed_sha: archive.reviewed_sha,
    verdict: archive.verdict, intent_aligned: archive.intent_aligned };
  for (const [key, value] of Object.entries(expected)) assert.equal(step.payload[key], value, key);

  function correlate(review) {
    return correlateFacts({ repo, facts: [
      ...transcript,
      { kind: 'occ_instance', source: 'occ', fact_id: 'inst', repo, ts, payload: {
        instance_id: 'i', created_at: ts, target_ref: 'refs/heads/feat/ui', contract_version: 1, reviews: [review] } },
      { kind: 'ledger_turn', source: 'ledger', fact_id: 'turn', repo, ts, payload: {
        event_id: 'evt-review', preflight_event_id: 'evt-review', provider: 'codex', action: 'turn_complete',
        turn_started: true, session_id: 'session', turn_id: 'review-turn', instance_id: 'i', branch: 'feat/ui',
        metrics: { policy_id: 'guard:rpc_roles.review.cow', input_tokens: 40, output_tokens: 10 } } },
      { kind: 'ledger_agy_step', source: 'ledger', fact_id: 'step', repo, ts, payload: {
        event_id: 'e1', provider: 'agy', action: 'agy_response', conv_id, step_index: 1, step_ts: ts,
        metrics: { input_tokens: 15 } } },
    ] });
  }
  const linked = correlate(archive);
  assert.deepEqual(linked.steps.map(s => s.trace_id), ['tree:i']);
  assert.deepEqual(linked.grants.agy.get(conv_id).allowedSteps, new Set([1]));
  const pass = correlate({ ...archive, verdict: 'PASS', intent_aligned: true });
  for (const rejected of [pass, correlate({ ...archive, reviewed_sha: 'a'.repeat(40) })]) {
    assert.ok(!rejected.grants.agy.get(conv_id)?.allowedSteps.has(1));
    assert.ok(!rejected.steps.some(s => s.trace_id === 'tree:i'));
  }

  // Supply the same matching merge to both reductions so an absent merge cannot explain a missing edge.
  function mergeEvidence(result, status) {
    const instances = new Map(result.instances);
    const row = instances.get('i');
    assert.ok(row);
    instances.set('i', { ...row, merged_at: ts, merge: { verified_sha: archive.reviewed_sha } });
    const graph = reduceTraceGraphs({ ...result, instances }).find(g => g.trace_id === 'tree:i');
    const merge = graph.nodes.find(n => n.kind === 'merge_commit');
    assert.ok(merge);
    assert.equal(graph.nodes.find(n => n.kind === 'review_infer').status, status);
    return graph.edges.filter(e => e.kind === 'review_verdict' && e.to === merge.id).map(e => e.artifact_id);
  }
  assert.deepEqual(mergeEvidence(linked, 'blocked'), []);
  assert.deepEqual(mergeEvidence(pass, 'passed'), [archive.reviewed_sha]);
});
"""


class ObserverOutputTests(unittest.TestCase):
    def oversized_review(self):
        payload = {**REVIEW, 'summary': '审查' * (MCP_OUTPUT_LIMIT_BYTES // 6 + 1)}
        self.assertGreater(len(payload['summary'].encode('utf-8')), MCP_OUTPUT_LIMIT_BYTES)
        frame = encode_cli_receipt(payload, 'mcp', command='review')
        self.assertLessEqual(len(frame), MCP_OUTPUT_LIMIT_BYTES)
        self.assertTrue(frame.endswith(b'\n'))
        receipt = json.loads(frame)
        self.assertIs(receipt['ok'], False)
        self.assertIs(receipt['truncated'], True)
        self.assertIs(receipt['evidence_incomplete'], True)
        self.assertEqual(receipt['preflight_event_id'], REVIEW['preflight_event_id'])
        self.assertEqual(receipt['verdict'], 'ISSUES_FOUND')
        return frame.decode('utf-8')

    def test_observer_consumes_python_frames(self):
        status = {'ok': True, 'branches': [
            {'branch': 'feat/ui', 'instance_id': 'i', 'goal': 'private-goal'},
        ]}
        history = {**status, 'runs': [{'run_id': 'run1', 'branch': 'feat/ui'}], 'total_runs': 1,
                   'merges': [], 'total_merges': 0}
        frames = {
            'branch': encode_cli_receipt(status, 'cli', command='status').decode('utf-8'),
            'history': encode_cli_receipt(history, 'cli', command='status').decode('utf-8'),
            'review': self.oversized_review(),
        }
        result = subprocess.run(
            ['node', '--input-type=module', '-e', NODE_EXAM], cwd=OBSERVER_TESTS,
            input=json.dumps(frames, ensure_ascii=False), encoding='utf-8', capture_output=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_post_tool_replay_keeps_one_distinct_incomplete_error(self):
        with TemporaryDirectory() as directory:
            root = Path(directory) / 'ledger'
            ledger = FactLedger(root)
            runtime = SimpleNamespace(ledger=ledger)
            call = {'name': 'bbx_review', 'args': {'repo': directory, 'branch': 'feat/ui'}}
            complete = encode_cli_receipt(REVIEW, 'mcp', command='review').decode('utf-8')
            incomplete = self.oversized_review()
            for frame, failed, counts in ((complete, False, (1, 0)), (incomplete, True, (2, 1))):
                result = {'isError': failed, 'content': [{'type': 'text', 'text': frame}]}
                event = json.dumps({'toolCall': call, 'toolResult': result})
                for _ in range(2):
                    handle_post_tool_use(event, runtime)
                    stats = ledger.summarize_recent()
                    self.assertEqual((stats.total_events, stats.anomaly_count), counts)
            rows = [json.loads(line) for path in (root / 'events').glob('*.jsonl')
                    for line in path.read_text(encoding='utf-8').splitlines()]
            success, = [row for row in rows if row['exit_code'] == 0]
            error, = [row for row in rows if row['exit_code'] != 0]
            self.assertEqual(success['preflight_event_id'], 'evt-review')
            self.assertEqual(error['idempotency_key'], 'post_error_evt-review')
            self.assertNotIn('preflight_event_id', error)
            self.assertEqual(error['anomaly_type'], 'TOOL_EXEC_ERROR')
