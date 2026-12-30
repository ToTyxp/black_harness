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

import { jsonl, saveLead, diagnostics, assertDiagnostics, assertGraphAlerts, secondRepo, rollout,
  agyResponse, toolReceipt, agyCall, savePlanRelay, mockEndpoint } from './reader_helpers.mjs';

test('supported Python CLI cross-repo status revokes whole-session prose, handoff errors omit fake tails, and hashed delegations reconcile', async t => {
  const f = fixture(t);
  const { dir, repo, root, journal, save, branch, ts } = f;
  const foreignRepo = join(dir, 'foreign-repo');
  save(join(root, 'instances/ui.json'), branch);

  // 1. Handoff conflict without verification omits raw diagnostic.error from join_verify.output_tail,
  //    while real SHARED_MERGE_VERIFY_FAILED diagnostic.verify.output_tail is preserved.
  save(join(root, 'runs/handoff-tail.json'), {
    run_id: 'handoff-tail', instance_id: branch.instance_id, planned_slices: ['drift', 'verify_fail'],
    slices: {
      drift: {
        staged_round_id: 'r1', staged_oid: 'a'.repeat(40),
        rounds: [{ round_id: 'r1', generation: 1, dispatch_kind: 'edits', state: 'finished',
          ok: true, fence_ok: true, pinned_oid: 'a'.repeat(40),
          verify: { ok: true, exec_ms: 4, output_tail: 'LOCAL_OK' } }],
      },
      verify_fail: {
        staged_round_id: 'r1', staged_oid: 'b'.repeat(40),
        rounds: [{ round_id: 'r1', generation: 1, dispatch_kind: 'edits', state: 'finished',
          ok: true, fence_ok: true, pinned_oid: 'b'.repeat(40),
          verify: { ok: true, exec_ms: 5, output_tail: 'LOCAL_OK_2' } }],
      },
    },
    publications: [{
      mode: 'handoff', conflicted_slices: ['drift', 'verify_fail'],
      conflict_diagnostics: {
        drift: { ok: false, phase: 'land', code: 'API_PIN_DRIFT', error: 'UNBOUNDED_EXCEPTION_SECRET_TEXT' },
        verify_fail: {
          ok: false, phase: 'land', code: 'SHARED_MERGE_VERIFY_FAILED', error: 'UNBOUNDED_WRAPPER_ERROR',
          verify: { ok: false, exit_code: 1, reason: 'VERIFY_NONZERO_EXIT', exec_ms: 19, output_tail: 'BOUNDED_REAL_VERIFY_TAIL' },
        },
      },
    }],
  });
  const driftDetail = await readDetail(repo, 'slice:handoff-tail/drift/1');
  assert.equal(driftDetail.join_verify.ok, false);
  assert.equal(driftDetail.join_verify.reason, 'API_PIN_DRIFT');
  assert.equal(driftDetail.join_verify.output_tail, null);
  assert.doesNotMatch(JSON.stringify(driftDetail), /UNBOUNDED_EXCEPTION_SECRET_TEXT/);
  const realVerifyDetail = await readDetail(repo, 'slice:handoff-tail/verify_fail/1');
  assert.equal(realVerifyDetail.join_verify.reason, 'VERIFY_NONZERO_EXIT');
  assert.equal(realVerifyDetail.join_verify.output_tail, 'BOUNDED_REAL_VERIFY_TAIL');
  assert.doesNotMatch(JSON.stringify(realVerifyDetail), /UNBOUNDED_WRAPPER_ERROR/);

  // 2. Real production delegate_open event (only workspace_hash) reconciles into raw/accounted counts & auditReplay
  //    without granting AGY body/step authorization on its own.
  const coordId = 'c0000000-0000-4000-8000-000000000099';
  const coordPath = join(dir, `.gemini/antigravity/brain/${coordId}/.system_generated/logs/transcript.jsonl`);
  const workspaceHash = createHash('sha256').update(repo).digest('hex');
  const foreignHash = createHash('sha256').update(foreignRepo).digest('hex');
  for (const cliLine of [
    `python3 /opt/releases/v1/bbx-runtime/assembly/bbx_cli.py status ${foreignRepo}`,
    `python3 -B /opt/releases/v1/bbx-runtime/assembly/bbx_cli.py status ../relative`,
    `/usr/bin/python3.12 -Es -- /opt/releases/v1/bbx-runtime/assembly/"bbx_cli.py" status ${foreignRepo} run_1 slice_1`,
  ]) {
    save(coordPath, jsonl([
      { type: 'USER_INPUT', created_at: ts, content: 'PRIVATE_CROSS_REPO_PROMPT' },
      { type: 'PLANNER_RESPONSE', created_at: ts, step_index: 1, content: 'PRIVATE_STEP_1_PROSE',
        tool_calls: [{ id: 'br1', name: 'call_mcp_tool', arguments: JSON.stringify({
          ServerName: 'bbx-runtime_bbx', ToolName: 'bbx_branch',
          Arguments: JSON.stringify({ repo, branch: 'feat/ui', gate: 'true', goal: 'g' }) }) }] },
      { type: 'GENERIC', created_at: ts, tool_call_id: 'br1', content: JSON.stringify({
        ok: true, branch: 'feat/ui', target_ref: branch.target_ref, instance_id: branch.instance_id, contract_version: 1 }) },
      { type: 'PLANNER_RESPONSE', created_at: ts, step_index: 2, content: 'PRIVATE_FOREIGN_STATUS_PROSE',
        tool_calls: [{ id: 'st2', name: 'run_command', arguments: JSON.stringify({ CommandLine: cliLine }) }] },
      { type: 'GENERIC', created_at: ts, tool_call_id: 'st2', content: 'FOREIGN_STATUS_OUTPUT' },
      { type: 'PLANNER_RESPONSE', created_at: ts, step_index: 3, content: 'PRIVATE_FORGED_DELEGATE_PROSE',
        tool_calls: [{ id: 'del3', name: 'call_mcp_tool', arguments: JSON.stringify({
          ServerName: 'bbx-runtime_bbx', ToolName: 'bbx_delegate',
          Arguments: JSON.stringify({ repo, branch: 'feat/ui', action: 'open' }) }) }] },
      { type: 'GENERIC', created_at: ts, tool_call_id: 'del3', content: JSON.stringify({
        ok: true, preflight_event_id: 'evt_del_open_1', instance_id: branch.instance_id }) },
    ]));
    save(journal, jsonl([
      { event_id: 'evt_hook_br1', ts, component: 'runtime_hook', action: 'post_tool_bbx',
        exit_code: 0, is_anomaly: false, anomaly_type: 'NONE',
        local_only: { repo, workspace: repo, conversation_id: coordId, transcript_path: coordPath, raw_diag: '' } },
      { event_id: 'evt_del_open_1', ts, ts_minute: ts.slice(0, 16) + 'Z', repo_hash: 'repo_' + workspaceHash.slice(0, 12),
        component: 'worktree_occ', action: 'delegate_open', exit_code: 0, duration_ms: 12,
        is_anomaly: false, anomaly_type: 'NONE', local_only: { workspace_hash: workspaceHash } },
      { event_id: 'evt_del_foreign', ts, ts_minute: ts.slice(0, 16) + 'Z', repo_hash: 'repo_' + foreignHash.slice(0, 12),
        component: 'worktree_occ', action: 'delegate_open', exit_code: 0, duration_ms: 8,
        is_anomaly: false, anomaly_type: 'NONE', local_only: { workspace_hash: foreignHash } },
      agyResponse(repo, coordId, 1, ts, 20),
      agyResponse(repo, coordId, 2, ts, 25),
      agyResponse(repo, coordId, 3, ts, 15),
    ]));
    const replay = await readTraceReplay(repo);
    assert.equal(auditReplay(replay).dual_bill_ok, true);
    assert.equal(replay.snapshot.raw_counts.occ_ops, 1);
    assert.equal(replay.snapshot.accounted_counts.occ_ops, 1);
    assert.equal(replay.snapshot.raw_counts.ledger_events, 5);
    assert.equal(replay.snapshot.accounted_counts.ledger_events, 5);
    assert.ok(replay.snapshot.traces.flatMap(g => g.nodes).some(n => n.id === 'event:evt_del_open_1' && n.exec_kind === 'det'));
    assert.ok(!replay.snapshot.traces.flatMap(g => g.nodes).some(n => n.id === 'event:evt_del_foreign'));
    const detail = await readDetail(repo, `agy:${coordId}`);
    // Whole-session prose is revoked (only step 1 verified tool summary allowed; step 2 foreign Python CLI & step 3 unhooked delegate withheld)
    assert.deepEqual(detail.steps.map(s => [s.step_index, s.summary]), [[1, 'bbx_branch']]);
    assert.doesNotMatch(JSON.stringify(detail),
      /PRIVATE_CROSS_REPO_PROMPT|PRIVATE_STEP_1_PROSE|PRIVATE_FOREIGN_STATUS_PROSE|FOREIGN_STATUS_OUTPUT|PRIVATE_FORGED_DELEGATE_PROSE/);
  }
});

test('copied repository cannot claim original child worktree AGY prose, while renamed owner preserves attribution', async t => {
  const f = fixture(t);
  const { dir, repo, root, journal, save, branch, ts } = f;
  const commonGit = join(repo, '.git');
  const commonStat = statSync(commonGit);
  const wsId = createHash('sha256').update(commonGit).digest('hex').slice(0, 16);
  const wsRoot = join(dir, '.bbx-worktrees-' + wsId);
  const childWt = childPath(wsRoot, branch.target_ref);
  mkdirSync(childWt, { recursive: true });
  save(join(root, 'workspace_id'), wsId);
  const bindingPath = join(wsRoot, '.bbx-workspace.json');
  const bindingRecord = {
    version: 1, workspace_id: wsId, common_git: commonGit,
    common_dev: commonStat.dev, common_ino: commonStat.ino,
  };
  save(bindingPath, bindingRecord);
  save(join(root, 'instances/ui.json'), {
    ...branch,
    gate_evidence: { instance_id: branch.instance_id, created_at: ts, child_wt: childWt },
  });
  save(join(root, 'runs/r1.json'), {
    run_id: 'r1', instance_id: branch.instance_id, target_ref: branch.target_ref,
    planned_slices: ['s'], slices: { s: { spec: { intent: 'PRIVATE_SLICE_INTENT' }, rounds: [] } },
  });

  const coordId = 'c0000000-0000-4000-8000-000000000188';
  const coordPath = join(dir, `.gemini/antigravity/brain/${coordId}/.system_generated/logs/transcript.jsonl`);
  save(coordPath, jsonl([
    { type: 'USER_INPUT', created_at: ts, content: 'ORIGINAL_COORDINATOR_SECRET_PROSE' },
    { type: 'PLANNER_RESPONSE', created_at: ts, step_index: 1, content: 'ORIGINAL_STEP_SECRET_PROSE',
      tool_calls: [{ id: 'b1', name: 'call_mcp_tool', arguments: JSON.stringify({
        ServerName: 'bbx-runtime_bbx', ToolName: 'bbx_branch',
        Arguments: JSON.stringify({ repo, branch: 'feat/ui', gate: 'true', goal: 'g' }) }) }] },
    { type: 'GENERIC', created_at: ts, tool_call_id: 'b1', content: JSON.stringify({
      ok: true, branch: 'feat/ui', target_ref: branch.target_ref, instance_id: branch.instance_id, contract_version: 1 }) },
  ]));
  // AGY Stop hook runs inside child_wt, recording workspace=childWt, repo=childWt
  save(journal, jsonl([
    { event_id: 'evt_child_hook', ts, component: 'runtime_hook', action: 'post_tool_bbx',
      exit_code: 0, is_anomaly: false, anomaly_type: 'NONE',
      local_only: { repo: childWt, workspace: childWt, conversation_id: coordId, transcript_path: coordPath, raw_diag: '' } },
    agyResponse(childWt, coordId, 1, ts, 42),
  ]));

  // Original repo owns childWt and reads full coordinator prose
  const origSnap = await readTraceSnapshot(repo);
  assert.equal(origSnap.workspace_conflict, undefined);
  assert.equal(origSnap.raw_counts.agy_steps, 1);
  const origDetail = await readDetail(repo, `agy:${coordId}`);
  assert.match(JSON.stringify(origDetail), /ORIGINAL_COORDINATOR_SECRET_PROSE/);

  // 1. Copy repo in same parent directory (inherits .git/bbx/workspace_id)
  const copyRepo = join(dir, 'repo-copy');
  cpSync(repo, copyRepo, { recursive: true });
  const copySnap = await readTraceSnapshot(copyRepo);
  assert.equal(copySnap.workspace_conflict, true);
  assert.equal(copySnap.raw_counts.agy_steps, 0);
  await assert.rejects(readDetail(copyRepo, `agy:${coordId}`), /INVALID_DETAIL/);
  await assert.rejects(readDetail(copyRepo, 'slice:r1/s'), /INVALID_DETAIL/);

  // Even if .bbx-workspace.json is temporarily missing while workspace_id belongs to live original repo, copy is still denied
  unlinkSync(bindingPath);
  const unboundCopySnap = await readTraceSnapshot(copyRepo);
  assert.equal(unboundCopySnap.workspace_conflict, true);
  assert.equal(unboundCopySnap.raw_counts.agy_steps, 0);
  await assert.rejects(readDetail(copyRepo, `agy:${coordId}`), /INVALID_DETAIL/);
  save(bindingPath, bindingRecord);

  // 2. Legitimately rename original repo (keeps common .git dev & ino): preserves childWt attribution & prose auth
  const renamedRepo = join(dir, 'repo-renamed');
  renameSync(repo, renamedRepo);
  const renamedSnapBeforeRepair = await readTraceSnapshot(renamedRepo);
  assert.equal(renamedSnapBeforeRepair.workspace_conflict, undefined);
  assert.equal(renamedSnapBeforeRepair.raw_counts.agy_steps, 1);
  const renamedDetail = await readDetail(renamedRepo, `agy:${coordId}`);
  assert.match(JSON.stringify(renamedDetail), /ORIGINAL_COORDINATOR_SECRET_PROSE/);
});

test('new-session blocked worker reusing candidate inherits original need_context ranges while completed fresh session stays isolated', async t => {
  const f = fixture(t);
  const { repo, root, save, branch } = f;
  save(join(root, 'instances/ui.json'), branch);
  rollout(f, 'sess-orig', [
    ['t-orig-ctx', JSON.stringify({ state: 'need_context', reads: [
      { path: 'base.txt', start_line: 1, end_line: 10 },
    ] })],
    ['t-orig-done', 'exported candidate'],
  ]);
  rollout(f, 'sess-blocked', [
    ['t-blk-ctx', JSON.stringify({ state: 'need_context', reads: [
      { path: 'src/protected.txt', start_line: 1, end_line: 1 },
    ] })],
    ['t-blk-stop', JSON.stringify({ state: 'blocked', summary: 'need upstream clarification' })],
    ['t-blk-final', 'completed continuation after blocked reuse'],
  ]);
  rollout(f, 'sess-isolated', [
    ['t-iso-done', 'independently completed new session'],
  ]);
  save(join(root, 'runs/blocked-reuse.json'), {
    run_id: 'blocked-reuse', instance_id: branch.instance_id, planned_slices: ['one'],
    slices: {
      one: {
        generation: 4,
        rounds: [
          {
            round_id: 'r1', generation: 1, dispatch_kind: 'worker', state: 'finished', ok: true, fence_ok: true,
            session_id: null, worker_state: 'completed', pinned_oid: '1'.repeat(40), candidate_round_id: 'r1',
            dynamic_read_pins: [{ path: 'base.txt', blob_oid: 'a'.repeat(40) }],
            attempt_states: { a1: 'started' }, context_attempt_states: { 'a1:ctx1': 'started' },
            prior_turn_ids: { a1: 't-orig-ctx' },
            turn: { session_id: 'sess-orig', turn_id: 't-orig-done', worker_state: 'completed', exit_code: 0 },
            verify: { ok: true, exec_ms: 5 },
          },
          {
            round_id: 'r2', generation: 2, dispatch_kind: 'worker', state: 'finished', ok: false, fence_ok: true,
            session_id: null, worker_state: 'blocked', pinned_oid: '1'.repeat(40), candidate_round_id: 'r1',
            dynamic_read_pins: [
              { path: 'base.txt', blob_oid: 'a'.repeat(40) },
              { path: 'src/protected.txt', blob_oid: 'b'.repeat(40) },
            ],
            attempt_states: { a2: 'started' }, context_attempt_states: { 'a2:ctx1': 'started' },
            prior_turn_ids: { a2: 't-blk-ctx' },
            turn: { session_id: 'sess-blocked', turn_id: 't-blk-stop', worker_state: 'blocked', exit_code: 0 },
          },
          {
            round_id: 'r3', generation: 3, dispatch_kind: 'worker', state: 'finished', ok: true, fence_ok: true,
            session_id: 'sess-blocked', worker_state: 'completed', pinned_oid: '3'.repeat(40), candidate_round_id: 'r3',
            dynamic_read_pins: [
              { path: 'base.txt', blob_oid: 'a'.repeat(40) },
              { path: 'src/protected.txt', blob_oid: 'b'.repeat(40) },
            ],
            attempt_states: { a3: 'started' },
            turn: { session_id: 'sess-blocked', turn_id: 't-blk-final', worker_state: 'completed', exit_code: 0 },
            verify: { ok: true, exec_ms: 6 },
          },
          {
            round_id: 'r4', generation: 4, dispatch_kind: 'worker', state: 'finished', ok: true, fence_ok: true,
            session_id: null, worker_state: 'completed', pinned_oid: '4'.repeat(40), candidate_round_id: 'r4',
            dynamic_read_pins: [{ path: 'base.txt', blob_oid: 'a'.repeat(40) }],
            attempt_states: { a4: 'started' },
            turn: { session_id: 'sess-isolated', turn_id: 't-iso-done', worker_state: 'completed', exit_code: 0 },
            verify: { ok: true, exec_ms: 4 },
          },
        ],
      },
    },
  });

  // Positive 1: r2 (new session returning blocked & reusing candidate r1) retains both r1 and r2 need_context ranges
  const blockedDetail = await readDetail(repo, 'slice:blocked-reuse/one/2');
  assert.deepEqual(blockedDetail.reads, [
    { path: 'base.txt', start_line: 1, end_line: 10 },
    { path: 'src/protected.txt', start_line: 1, end_line: 1 },
  ]);
  assert.equal(blockedDetail.ranges_unavailable, false);

  // Positive 2: r3 (same-session continuation of r2) also retains both inherited ranges
  const continuedDetail = await readDetail(repo, 'slice:blocked-reuse/one/3');
  assert.deepEqual(continuedDetail.reads, [
    { path: 'base.txt', start_line: 1, end_line: 10 },
    { path: 'src/protected.txt', start_line: 1, end_line: 1 },
  ]);

  // Negative counterexample: r4 (independently completed new session pinning base.txt initially) inherits nothing
  const isolatedDetail = await readDetail(repo, 'slice:blocked-reuse/one/4');
  assert.deepEqual(isolatedDetail.reads, []);
  assert.equal(isolatedDetail.ranges_unavailable, true);
});

test('multi-repo coordinator foreign squad-lead dispatch and foreign Cwd withhold prose, and 6h status window suppresses stale cross-day gate alerts', async t => {
  const f = fixture(t);
  const { dir, repo, root, save, branch, ts } = f;
  const now = Date.parse(ts);
  const foreignRepo = join(dir, 'repo-b');
  save(join(root, 'instances/ui.json'), branch);

  // 1. Multi-workspace Stop meters repo A while step 2 dispatches squad lead to repo B (and step 3 runs foreign Cwd)
  const coordId = 'c0000000-0000-4000-8000-000000000277';
  const coordPath = join(dir, `.gemini/antigravity/brain/${coordId}/.system_generated/logs/transcript.jsonl`);
  save(coordPath, jsonl([
    { type: 'USER_INPUT', created_at: ts, content: 'MULTI_REPO_PRIVATE_USER_PROMPT' },
    { type: 'PLANNER_RESPONSE', created_at: ts, step_index: 1, content: 'MULTI_REPO_STEP1_PROSE',
      tool_calls: [{ id: 'b1', name: 'call_mcp_tool', arguments: JSON.stringify({
        ServerName: 'bbx-runtime_bbx', ToolName: 'bbx_branch',
        Arguments: JSON.stringify({ repo, branch: 'feat/ui', gate: 'true', goal: 'g' }) }) }] },
    { type: 'GENERIC', created_at: ts, tool_call_id: 'b1', content: JSON.stringify({
      ok: true, branch: 'feat/ui', target_ref: branch.target_ref, instance_id: branch.instance_id, contract_version: 1 }) },
    { type: 'PLANNER_RESPONSE', created_at: ts, step_index: 2, content: 'FOREIGN_SQUAD_DISPATCH_SECRET',
      tool_calls: [{ id: 's2', name: 'invoke_subagent', arguments: JSON.stringify({
        TypeName: 'bbx-squad-lead', Role: 'Repo B Squad Lead',
        Prompt: `[SUBAGENT_LOCK role=squad_lead branch=feat/b-work repo=${foreignRepo} protect=AGENTS.md]`,
      }) }] },
    { type: 'GENERIC', created_at: ts, tool_call_id: 's2', content: JSON.stringify({ conversationId: 'sub-b' }) },
    { type: 'PLANNER_RESPONSE', created_at: ts, step_index: 3, content: 'FOREIGN_CWD_COMMAND_SECRET',
      tool_calls: [{ id: 'c3', name: 'run_command', arguments: JSON.stringify({
        CommandLine: 'make test', Cwd: foreignRepo,
      }) }] },
    { type: 'GENERIC', created_at: ts, tool_call_id: 'c3', content: 'FOREIGN_TEST_STDOUT' },
  ]));

  // 2. Cross-day two-branch scenario: yesterday's branch failed gate then passed & merged; today's branch is active
  const yesterdayMs = now - 24 * 3600 * 1000;
  const yesterdayFailTs = new Date(yesterdayMs).toISOString();
  const yesterdayPassTs = new Date(yesterdayMs + 60_000).toISOString();
  const yesterdayMergeTs = new Date(yesterdayMs + 120_000).toISOString();
  const yesterdayJournal = join(dir, 'logs/events', yesterdayFailTs.slice(0, 10) + '.jsonl');
  const todayJournal = join(dir, 'logs/events', ts.slice(0, 10) + '.jsonl');

  const oldMergeReceipt = {
    instance_id: 'inst-yesterday', target_ref: 'refs/heads/feat/yesterday',
    dest_ref: 'refs/heads/main', verified_sha: 'a'.repeat(40), main_after: 'a'.repeat(40),
  };
  save(join(root, 'merges/inst-yesterday.json'), oldMergeReceipt);
  save(join(root, 'merges/inst-yesterday.history'), {
    ...oldMergeReceipt, contract_version: 1,
    created_at: new Date(yesterdayMs - 300_000).toISOString(),
    merged_at: yesterdayMergeTs,
    reviews: [{
      round: 1, contract_version: 1, reviewed_sha: 'a'.repeat(40), main_base_sha: '0'.repeat(40),
      verdict: 'PASS', intent_aligned: true, ended_at: yesterdayPassTs,
    }],
  });
  save(yesterdayJournal, jsonl([
    { event_id: 'evt_yesterday_gate', ts: yesterdayFailTs, component: 'bbx_cli', action: 'review_gate_failed',
      exit_code: 1, is_anomaly: true, anomaly_type: 'VERIFY_CMD_FAILED',
      local_only: { repo, workspace: repo, raw_diag: 'REVIEW_GATE_FAILED' },
      metrics: { instance_id: 'inst-yesterday', branch: 'feat/yesterday' } },
  ]));
  save(todayJournal, jsonl([
    { event_id: 'evt_today_hook', ts, component: 'runtime_hook', action: 'post_tool_bbx',
      exit_code: 0, is_anomaly: false, anomaly_type: 'NONE',
      local_only: { repo, workspace: repo, conversation_id: coordId, transcript_path: coordPath, raw_diag: '' } },
    agyResponse(repo, coordId, 1, ts, 15),
    agyResponse(repo, coordId, 2, ts, 18),
    agyResponse(repo, coordId, 3, ts, 12),
  ]));

  // Status view enforces 6h ACTIVE_WINDOW_HOURS so hidden merged yesterday branch never reactivates HARD_EXEC_FAIL
  const status = await readStatus(repo, now);
  assert.equal(status.events.some(e => e.event_id === 'evt_yesterday_gate'), false);
  const diag = diagnostics(status, repo, now);
  assert.deepEqual(diag.active, []);

  // 14-day trace snapshot & replay still retain and close yesterday's gate failure with 100% DualBill conservation
  const replay = await readTraceReplay(repo, now);
  assert.equal(auditReplay(replay).dual_bill_ok, true);
  assert.ok(replay.snapshot.raw_counts.occ_ops >= 1);
  assert.equal(replay.snapshot.alerts.active.some(a => a.code === 'HARD_EXEC_FAIL'), false);

  // Coordinator detail withholds cross-repo prose and retains only verified local step 1 tool summary
  const detail = await readDetail(repo, `agy:${coordId}`);
  assert.deepEqual(detail.steps.map(s => [s.step_index, s.summary]), [[1, 'bbx_branch']]);
  assert.doesNotMatch(JSON.stringify(detail),
    /MULTI_REPO_PRIVATE_USER_PROMPT|MULTI_REPO_STEP1_PROSE|FOREIGN_SQUAD_DISPATCH_SECRET|FOREIGN_CWD_COMMAND_SECRET|FOREIGN_TEST_STDOUT/);
});

test('repo named bbx preserves squad lead and single-repo prose across git -C and plan reads while multi-repo read_file revokes prose', async t => {
  const f = fixture(t);
  const { dir, journal, save, ts } = f;
  const bbxRepo = join(dir, 'bbx');
  const bbxRoot = join(bbxRepo, '.git/bbx');
  const foreignRepo = join(dir, 'repo-b');
  mkdirSync(bbxRoot, { recursive: true });
  mkdirSync(join(bbxRepo, '.git/objects'));
  mkdirSync(join(bbxRepo, '.git/refs'));
  save(join(bbxRepo, '.git/HEAD'), 'ref: refs/heads/main');
  save(join(bbxRepo, 'README.md'), '# bbx local readme');
  save(join(foreignRepo, 'secret.env'), 'REPO_B_SECRET_KEY=hunter2');

  const at = n => new Date(Date.parse(ts) + n * 1000).toISOString();
  const singleCoordId = 'c0000000-0000-4000-8000-000000000311';
  const leadId = 'c0000000-0000-4000-8000-000000000312';
  const mixedCoordId = 'c0000000-0000-4000-8000-000000000313';
  const planPath = join(dir, `.gemini/antigravity/brain/${singleCoordId}/implementation_plan.md`);
  save(planPath, '# Approved Plan for feat/bbx-trace');

  const bbxBranch = {
    target_ref: 'refs/heads/feat/bbx-trace', instance_id: 'inst-bbx-1', contract_version: 1,
    gate_evidence: { instance_id: 'inst-bbx-1', created_at: at(0) },
    contract: { base_ref: 'refs/heads/main', plan: planPath, protect: ['AGENTS.md'] },
  };
  save(join(bbxRoot, 'instances/bbx-trace.json'), bbxBranch);
  save(join(bbxRoot, 'runs/run-bbx-1.json'), {
    run_id: 'run-bbx-1', instance_id: bbxBranch.instance_id, target_ref: bbxBranch.target_ref,
    planned_slices: ['s1'], slices: { s1: { rounds: [] } },
  });

  // 1. Single-repo coordinator on /.../bbx reading local README + running git -C /.../bbx status
  const singleCoordPath = join(dir, `.gemini/antigravity/brain/${singleCoordId}/.system_generated/logs/transcript.jsonl`);
  save(singleCoordPath, jsonl([
    { type: 'USER_INPUT', created_at: at(0), content: 'SINGLE_REPO_BBX_COORDINATOR_GOAL' },
    { type: 'PLANNER_RESPONSE', created_at: at(1), step_index: 1, content: 'SINGLE_COORD_OPEN_BRANCH',
      tool_calls: [{ id: 'cb1', name: 'bbx_branch', arguments: JSON.stringify({
        repo: bbxRepo, branch: 'feat/bbx-trace', plan: planPath, gate: 'true',
      }) }] },
    { type: 'GENERIC', created_at: at(1), tool_call_id: 'cb1', content: JSON.stringify({
      ok: true, branch: 'feat/bbx-trace', target_ref: bbxBranch.target_ref, instance_id: bbxBranch.instance_id, contract_version: 1,
    }) },
    { type: 'PLANNER_RESPONSE', created_at: at(2), step_index: 2, content: 'SINGLE_COORD_LOCAL_INSPECT_PROSE',
      tool_calls: [
        { id: 'cr2', name: 'read_file', arguments: JSON.stringify({ Path: join(bbxRepo, 'README.md') }) },
        { id: 'cg2', name: 'run_command', arguments: JSON.stringify({ CommandLine: `git -C "${bbxRepo}" status --short` }) },
      ] },
    { type: 'GENERIC', created_at: at(2), tool_call_id: 'cr2', content: '# bbx local readme' },
    { type: 'GENERIC', created_at: at(2), tool_call_id: 'cg2', content: '' },
  ]));

  // 2. Squad lead locked to /.../bbx reading coordinator planPath + running git -C /.../bbx status + bbx_submit
  const leadPath = join(dir, `.gemini/antigravity/brain/${leadId}/.system_generated/logs/transcript.jsonl`);
  save(leadPath, jsonl([
    { type: 'USER_INPUT', created_at: at(2),
      content: `[SUBAGENT_LOCK role=squad_lead branch=feat/bbx-trace repo=${bbxRepo} protect=AGENTS.md]` },
    { type: 'PLANNER_RESPONSE', created_at: at(3), step_index: 1, content: 'SQUAD_LEAD_READ_PLAN_PROSE',
      tool_calls: [{ id: 'lp1', name: 'read_file', arguments: JSON.stringify({ Path: planPath }) }] },
    { type: 'GENERIC', created_at: at(3), tool_call_id: 'lp1', content: '# Approved Plan for feat/bbx-trace' },
    { type: 'PLANNER_RESPONSE', created_at: at(4), step_index: 2, content: 'SQUAD_LEAD_GIT_C_BBX_PROSE',
      tool_calls: [{ id: 'lg2', name: 'run_command', arguments: JSON.stringify({
        CommandLine: `git -C "${bbxRepo}" status --short`,
      }) }] },
    { type: 'GENERIC', created_at: at(4), tool_call_id: 'lg2', content: '' },
    { type: 'PLANNER_RESPONSE', created_at: at(5), step_index: 3, content: 'SQUAD_LEAD_SUBMIT_PROSE',
      tool_calls: [{ id: 'ls3', name: 'bbx_submit', arguments: JSON.stringify({
        repo: bbxRepo, branch: 'feat/bbx-trace', request_id: 'req-1', verify_cmd: 'true', allow: ['README.md'],
      }) }] },
    { type: 'GENERIC', created_at: at(5), tool_call_id: 'ls3', content: JSON.stringify({
      ok: true, instance_id: bbxBranch.instance_id, run_id: 'run-bbx-1', preflight_event_id: 'evt_sub_bbx_1',
    }) },
  ]));

  // 3. Multi-repo coordinator metered by Stop on /.../bbx that reads repo-b/secret.env via read_file
  const mixedCoordPath = join(dir, `.gemini/antigravity/brain/${mixedCoordId}/.system_generated/logs/transcript.jsonl`);
  save(mixedCoordPath, jsonl([
    { type: 'USER_INPUT', created_at: at(1), content: 'MULTI_WS_USER_PROMPT_WITH_B_CONTEXT' },
    { type: 'PLANNER_RESPONSE', created_at: at(2), step_index: 1, content: 'MIXED_STEP1_BRANCH_PROSE',
      tool_calls: [{ id: 'mb1', name: 'bbx_branch', arguments: JSON.stringify({
        repo: bbxRepo, branch: 'feat/bbx-trace', plan: planPath, gate: 'true',
      }) }] },
    { type: 'GENERIC', created_at: at(2), tool_call_id: 'mb1', content: JSON.stringify({
      ok: true, branch: 'feat/bbx-trace', target_ref: bbxBranch.target_ref, instance_id: bbxBranch.instance_id, contract_version: 1,
    }) },
    { type: 'PLANNER_RESPONSE', created_at: at(3), step_index: 2, content: 'MIXED_STEP2_FOREIGN_READ_PROSE',
      tool_calls: [{ id: 'mr2', name: 'read_file', arguments: JSON.stringify({
        Path: join(foreignRepo, 'secret.env'),
      }) }] },
    { type: 'GENERIC', created_at: at(3), tool_call_id: 'mr2', content: 'REPO_B_SECRET_KEY=hunter2' },
    { type: 'PLANNER_RESPONSE', created_at: at(4), step_index: 3, content: 'SUMMARIZED_HUNTER2_FROM_REPO_B', tool_calls: [] },
  ]));

  save(journal, jsonl([
    { event_id: 'evt_hook_single', ts: at(1), component: 'runtime_hook', action: 'post_tool_bbx',
      exit_code: 0, is_anomaly: false, anomaly_type: 'NONE',
      local_only: { repo: bbxRepo, workspace: bbxRepo, conversation_id: singleCoordId, transcript_path: singleCoordPath, raw_diag: '' } },
    { event_id: 'evt_sub_bbx_1', ts: at(5), component: 'worktree_occ', action: 'submit',
      exit_code: 0, duration_ms: 9, is_anomaly: false, anomaly_type: 'NONE',
      local_only: { repo: bbxRepo, workspace: bbxRepo },
      metrics: { instance_id: bbxBranch.instance_id, run_id: 'run-bbx-1', branch: 'feat/bbx-trace' } },
    { event_id: 'evt_hook_mixed', ts: at(2), component: 'runtime_hook', action: 'post_tool_bbx',
      exit_code: 0, is_anomaly: false, anomaly_type: 'NONE',
      local_only: { repo: bbxRepo, workspace: bbxRepo, conversation_id: mixedCoordId, transcript_path: mixedCoordPath, raw_diag: '' } },
    agyResponse(bbxRepo, singleCoordId, 1, at(1), 10),
    agyResponse(bbxRepo, singleCoordId, 2, at(2), 12),
    agyResponse(bbxRepo, leadId, 1, at(3), 14),
    agyResponse(bbxRepo, leadId, 2, at(4), 16),
    agyResponse(bbxRepo, leadId, 3, at(5), 18),
    agyResponse(bbxRepo, mixedCoordId, 1, at(2), 20),
    agyResponse(bbxRepo, mixedCoordId, 2, at(3), 22),
    agyResponse(bbxRepo, mixedCoordId, 3, at(4), 24),
  ]));

  const replay = await readTraceReplay(bbxRepo, Date.parse(at(10)));
  assert.equal(auditReplay(replay).dual_bill_ok, true);

  // Squad lead step 2 (git -C /.../bbx status) retains squad lead attribution on tree:inst-bbx-1
  const leadSteps = replay.linked.steps.filter(s => s.conv_id === leadId).sort((a, b) => a.step_index - b.step_index);
  assert.equal(leadSteps.length, 3);
  assert.ok(leadSteps.every(s => s.trace_id === `tree:${bbxBranch.instance_id}` && s.lead === true && !s.boundary));

  const singleDetail = await readDetail(bbxRepo, `agy:${singleCoordId}`);
  assert.match(JSON.stringify(singleDetail), /SINGLE_COORD_LOCAL_INSPECT_PROSE/);

  const leadDetail = await readDetail(bbxRepo, `agy:${leadId}`);
  assert.match(JSON.stringify(leadDetail), /SQUAD_LEAD_GIT_C_BBX_PROSE/);

  // Multi-repo coordinator prose is completely revoked after reading repo-b/secret.env
  const mixedDetail = await readDetail(bbxRepo, `agy:${mixedCoordId}`);
  assert.deepEqual(mixedDetail.steps.map(s => [s.step_index, s.summary]), [[1, 'bbx_branch']]);
  assert.doesNotMatch(JSON.stringify(mixedDetail),
    /MULTI_WS_USER_PROMPT_WITH_B_CONTEXT|MIXED_STEP1_BRANCH_PROSE|MIXED_STEP2_FOREIGN_READ_PROSE|REPO_B_SECRET_KEY|hunter2|SUMMARIZED_HUNTER2/);
});

test('AGY path ownership confirms Darwin case-insensitive aliases via filesystem identity and blocks case-distinct repos on case-sensitive volumes', async t => {
  const f = fixture(t);
  const { dir, repo, root, journal, save, branch, ts } = f;
  save(join(root, 'instances/ui.json'), branch);
  save(join(repo, 'README.md'), '# lowercase primary repo');
  const upperAlias = join(dir, 'REPO');
  const hasCaseInsensitiveAlias = Boolean(await fs.stat(upperAlias).catch(() => null));

  // 1. On case-insensitive APFS, upperAlias resolves to the exact same canonical path & inode as repo
  if (hasCaseInsensitiveAlias) {
    const ciConv = 'c0000000-0000-4000-8000-000000000601';
    const ciPath = join(dir, `.gemini/antigravity/brain/${ciConv}/.system_generated/logs/transcript.jsonl`);
    save(ciPath, jsonl([
      { type: 'USER_INPUT', created_at: ts, content: 'CASE_INSENSITIVE_SAME_REPO_PROMPT' },
      { type: 'PLANNER_RESPONSE', created_at: ts, step_index: 1, content: 'CI_STEP1_BRANCH',
        tool_calls: [{ id: 'ci1', name: 'bbx_branch', arguments: JSON.stringify({
          repo, branch: 'feat/ui', gate: 'true', goal: 'g',
        }) }] },
      { type: 'GENERIC', created_at: ts, tool_call_id: 'ci1', content: JSON.stringify({
        ok: true, branch: 'feat/ui', target_ref: branch.target_ref, instance_id: branch.instance_id, contract_version: 1,
      }) },
      { type: 'PLANNER_RESPONSE', created_at: ts, step_index: 2, content: 'CI_STEP2_ALIAS_READ_PROSE',
        tool_calls: [{ id: 'ci2', name: 'read_file', arguments: JSON.stringify({ Path: join(upperAlias, 'README.md') }) }] },
      { type: 'GENERIC', created_at: ts, tool_call_id: 'ci2', content: '# lowercase primary repo' },
    ]));
    save(journal, jsonl([
      { event_id: 'evt_ci_hook', ts, component: 'runtime_hook', action: 'post_tool_bbx',
        exit_code: 0, is_anomaly: false, anomaly_type: 'NONE',
        local_only: { repo, workspace: repo, conversation_id: ciConv, transcript_path: ciPath, raw_diag: '' } },
      agyResponse(repo, ciConv, 1, ts, 10),
      agyResponse(repo, ciConv, 2, ts, 11),
    ]));
    const ciDetail = await readDetail(repo, `agy:${ciConv}`);
    assert.match(JSON.stringify(ciDetail), /CASE_INSENSITIVE_SAME_REPO_PROMPT/);
    assert.match(JSON.stringify(ciDetail), /CI_STEP2_ALIAS_READ_PROSE/);
  }

  // 2. On a case-sensitive volume where /.../repo and /.../REPO are independent repositories with distinct canonical paths & inodes,
  //    both read_file(/.../REPO/secret.env) and bbx_status({ repo: /.../REPO }) must be rejected as foreign.
  let csUpperRepo = upperAlias;
  if (hasCaseInsensitiveAlias) {
    const backingRepo = secondRepo(f);
    save(join(backingRepo, 'secret.env'), 'CASE_SENSITIVE_UPPER_SECRET=topsecret');
    const remap = target => {
      if (typeof target !== 'string') return target;
      if (target === upperAlias) return backingRepo;
      if (target.startsWith(upperAlias + '/')) return backingRepo + target.slice(upperAlias.length);
      return target;
    };
    const origLstat = fs.lstat.bind(fs);
    const origRealpath = fs.realpath.bind(fs);
    const origOpen = fs.open.bind(fs);
    const origReaddir = fs.readdir.bind(fs);
    const origReadlink = fs.readlink.bind(fs);
    t.mock.method(fs, 'lstat', (p, ...rest) => origLstat(remap(p), ...rest));
    t.mock.method(fs, 'realpath', async (p, ...rest) => {
      const actual = await origRealpath(remap(p), ...rest);
      if (typeof p === 'string' && (p === upperAlias || p.startsWith(upperAlias + '/'))) {
        if (actual === backingRepo) return upperAlias;
        if (actual.startsWith(backingRepo + '/')) return upperAlias + actual.slice(backingRepo.length);
      }
      return actual;
    });
    t.mock.method(fs, 'open', (p, ...rest) => origOpen(remap(p), ...rest));
    t.mock.method(fs, 'readdir', (p, ...rest) => origReaddir(remap(p), ...rest));
    t.mock.method(fs, 'readlink', (p, ...rest) => origReadlink(remap(p), ...rest));
    syncBuiltinESMExports();
    t.after(() => {
      t.mock.restoreAll();
      syncBuiltinESMExports();
    });
  } else {
    mkdirSync(join(csUpperRepo, '.git/objects'), { recursive: true });
    mkdirSync(join(csUpperRepo, '.git/refs'), { recursive: true });
    save(join(csUpperRepo, '.git/HEAD'), 'ref: refs/heads/main');
    save(join(csUpperRepo, 'secret.env'), 'CASE_SENSITIVE_UPPER_SECRET=topsecret');
  }

  const csReadConv = 'c0000000-0000-4000-8000-000000000602';
  const csReadPath = join(dir, `.gemini/antigravity/brain/${csReadConv}/.system_generated/logs/transcript.jsonl`);
  save(csReadPath, jsonl([
    { type: 'USER_INPUT', created_at: ts, content: 'CS_READ_PRIVATE_USER_PROMPT' },
    { type: 'PLANNER_RESPONSE', created_at: ts, step_index: 1, content: 'CS_READ_STEP1_PROSE',
      tool_calls: [{ id: 'csr1', name: 'bbx_branch', arguments: JSON.stringify({
        repo, branch: 'feat/ui', gate: 'true', goal: 'g',
      }) }] },
    { type: 'GENERIC', created_at: ts, tool_call_id: 'csr1', content: JSON.stringify({
      ok: true, branch: 'feat/ui', target_ref: branch.target_ref, instance_id: branch.instance_id, contract_version: 1,
    }) },
    { type: 'PLANNER_RESPONSE', created_at: ts, step_index: 2, content: 'CS_READ_STEP2_FOREIGN_PROSE',
      tool_calls: [{ id: 'csr2', name: 'read_file', arguments: JSON.stringify({ Path: join(csUpperRepo, 'secret.env') }) }] },
    { type: 'GENERIC', created_at: ts, tool_call_id: 'csr2', content: 'CASE_SENSITIVE_UPPER_SECRET=topsecret' },
  ]));

  const csBbxConv = 'c0000000-0000-4000-8000-000000000603';
  const csBbxPath = join(dir, `.gemini/antigravity/brain/${csBbxConv}/.system_generated/logs/transcript.jsonl`);
  save(csBbxPath, jsonl([
    { type: 'USER_INPUT', created_at: ts, content: 'CS_BBX_PRIVATE_USER_PROMPT' },
    { type: 'PLANNER_RESPONSE', created_at: ts, step_index: 1, content: 'CS_BBX_STEP1_PROSE',
      tool_calls: [{ id: 'csb1', name: 'bbx_branch', arguments: JSON.stringify({
        repo, branch: 'feat/ui', gate: 'true', goal: 'g',
      }) }] },
    { type: 'GENERIC', created_at: ts, tool_call_id: 'csb1', content: JSON.stringify({
      ok: true, branch: 'feat/ui', target_ref: branch.target_ref, instance_id: branch.instance_id, contract_version: 1,
    }) },
    { type: 'PLANNER_RESPONSE', created_at: ts, step_index: 2, content: 'CS_BBX_STEP2_FOREIGN_STATUS_PROSE',
      tool_calls: [{ id: 'csb2', name: 'bbx_status', arguments: JSON.stringify({ repo: csUpperRepo }) }] },
    { type: 'GENERIC', created_at: ts, tool_call_id: 'csb2', content: JSON.stringify({ ok: true, runs: [] }) },
  ]));

  save(journal, jsonl([
    { event_id: 'evt_csr_hook', ts, component: 'runtime_hook', action: 'post_tool_bbx',
      exit_code: 0, is_anomaly: false, anomaly_type: 'NONE',
      local_only: { repo, workspace: repo, conversation_id: csReadConv, transcript_path: csReadPath, raw_diag: '' } },
    { event_id: 'evt_csb_hook', ts, component: 'runtime_hook', action: 'post_tool_bbx',
      exit_code: 0, is_anomaly: false, anomaly_type: 'NONE',
      local_only: { repo, workspace: repo, conversation_id: csBbxConv, transcript_path: csBbxPath, raw_diag: '' } },
    agyResponse(repo, csReadConv, 1, ts, 10),
    agyResponse(repo, csReadConv, 2, ts, 11),
    agyResponse(repo, csBbxConv, 1, ts, 12),
    agyResponse(repo, csBbxConv, 2, ts, 13),
  ]));

  const csReadDetail = await readDetail(repo, `agy:${csReadConv}`);
  assert.deepEqual(csReadDetail.steps.map(s => [s.step_index, s.summary]), [[1, 'bbx_branch']]);
  assert.doesNotMatch(JSON.stringify(csReadDetail),
    /CS_READ_PRIVATE_USER_PROMPT|CS_READ_STEP2_FOREIGN_PROSE|CASE_SENSITIVE_UPPER_SECRET|topsecret/);

  const csBbxDetail = await readDetail(repo, `agy:${csBbxConv}`);
  assert.deepEqual(csBbxDetail.steps.map(s => [s.step_index, s.summary]), [[1, 'bbx_branch']]);
  assert.doesNotMatch(JSON.stringify(csBbxDetail),
    /CS_BBX_PRIVATE_USER_PROMPT|CS_BBX_STEP2_FOREIGN_STATUS_PROSE/);
});
