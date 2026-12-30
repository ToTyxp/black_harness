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

test('bound review evidence retires the gate alert and preserves the latest semantic blocker', async t => {
  const { root, repo, branch, event, journal, save, ts } = fixture(t);
  const binding = { reviewed_sha: 'abc', main_base_sha: 'def', contract_version: 1 };
  save(join(root, 'instances/ui.json'), { ...branch,
    reviews: [{ ...binding, out_path: '/report', round: 1, verdict: 'ISSUES_FOUND', intent_aligned: true }],
    review_evidence: { 1: { ...binding, review_mode: 'incremental' } },
    gate_evidence: { ...branch.gate_evidence, review_times: {
      '/report': { started_at: ts, ended_at: ts, preflight_gate_ms: 37, review_llm_ms: 1250 },
    } },
  });
  save(journal, { ...event, action: 'verify_failed', ts: branch.gate_evidence.created_at, is_anomaly: true,
    metrics: { instance_id: branch.instance_id }, local_only: { repo, raw_diag: 'REVIEW_GATE_FAILED' } });
  const status = await readStatus(repo);
  assert.equal(status.events[0].action, 'review_gate_failed');
  const [review] = status.branches[0].reviews;
  assert.equal(review.mode, 'incremental');
  assert.equal(review.preflight_gate_ms, 37);
  assert.equal(review.review_llm_ms, 1250);
  assertDiagnostics(status, [['UNRESOLVED_BLOCK', 'REVIEW_ISSUES_FOUND', null]]);
  assertGraphAlerts(await readTraceSnapshot(repo), [['UNRESOLVED_BLOCK', 'review_infer:current:r1']],
    [['HARD_EXEC_FAIL', 'rev_gate_fail:current:e']]);
});

test('merged reviews preserve zero model time and expose missing legacy timings as null', async t => {
  const { root, repo, save, ts } = fixture(t);
  const receipt = { target_ref: 'refs/heads/feat/timed', instance_id: 'timed-merge', verified_sha: 'abc' };
  const review = { verdict: 'PASS', intent_aligned: true, reviewed_sha: receipt.verified_sha };
  save(join(root, 'merges/timed.json'), receipt);
  save(join(root, 'merges/timed.history'), { ...receipt, base_ref: 'refs/heads/main',
    child_wt: repo, created_at: ts, merged_at: ts, reviews: [
      { ...review, round: 1, started_at: ts, ended_at: ts },
      { ...review, round: 2, started_at: ts, ended_at: ts, review_mode: 'gate_only_skip',
        preflight_gate_ms: 42, review_llm_ms: 0 },
    ] });
  const { branches, merges } = await readStatus(repo);
  for (const rows of [branches, merges]) {
    const { reviews } = rows.find(row => row.instance_ref === receipt.instance_id);
    assert.deepEqual(reviews.map(r => [r.preflight_gate_ms, r.review_llm_ms]), [[null, null], [42, 0]]);
  }
});

test('foreign instance evidence cannot date a branch or supply review timings', async t => {
  const { root, repo, branch, save, ts } = fixture(t);
  save(join(root, 'instances/ui.json'), { ...branch,
    reviews: [{ out_path: '/report', round: 1, verdict: 'PASS', intent_aligned: true, reviewed_sha: 'abc' }],
    gate_evidence: { instance_id: 'other', child_wt: '/foreign', created_at: ts,
      review_times: { '/report': { started_at: ts, ended_at: ts, preflight_gate_ms: 17, review_llm_ms: 900 } } } });
  const [row] = (await readStatus(repo)).branches;
  assert.equal(row.created_at, null);
  assert.notEqual(row.child_wt, '/foreign');
  assert.equal(row.reviews[0].ended_at, null);
  assert.equal(row.reviews[0].preflight_gate_ms, null);
  assert.equal(row.reviews[0].review_llm_ms, null);
});

test('all active leases probe a positive host PID without sending a signal', async t => {
  const { root, repo, branch, save } = fixture(t);
  const probe = t.mock.method(process, 'kill', pid => {
    if (pid === 10) throw Object.assign(new Error(), { code: 'ESRCH' });
    if (pid === 11) throw Object.assign(new Error(), { code: 'EPERM' });
  });
  const slices = {};
  for (const [id, job_pid, state, claimed] of [['pending', 10, 'ACTIVE', false], ['lost', 10, 'ACTIVE', true],
    ['alive', 12, 'ACTIVE', true], ['denied', 11, 'ACTIVE', true], ['missing', null, 'ACTIVE', true],
    ['submitted', 10, 'SUBMITTED', true]]) {
    slices[id] = { reservation: {}, claimed, generation: 1, rounds: [], lease: { state, job_pid, slice_id: id,
      run_id: 'r', instance_id: branch.instance_id, branch: 'feat/ui', generation: 1, lease_id: `lease-${id}` } };
  }
  save(join(root, 'runs/r.json'), { run_id: 'r', instance_id: branch.instance_id,
    planned_slices: Object.keys(slices), slices });
  const { leases } = await readStatus(repo);
  assert.deepEqual(leases.map(l => l.state), ['UNKNOWN', 'UNKNOWN', 'ACTIVE', 'ACTIVE', 'UNKNOWN', 'SUBMITTED']);
  assert.deepEqual(probe.mock.calls.map(c => c.arguments), [[10, 0], [10, 0], [12, 0], [11, 0]]);
  save(join(root, 'runs/r.json'), { run_id: 'r', instance_id: branch.instance_id,
    planned_slices: ['lost'], slices: { lost: slices.lost } });
  assertGraphAlerts(await readTraceSnapshot(repo), [['LEASE_UNKNOWN', 'wave_dispatch:r']], []);
});

test('lost shared hosts leave projected UNKNOWN rounds open despite matching ledger events', async t => {
  const { root, repo, branch, save, event, journal, ts } = fixture(t);
  t.mock.method(process, 'kill', pid => {
    if (pid === 10) throw Object.assign(new Error(), { code: 'ESRCH' });
  });
  const slices = {}, events = [];
  for (const [slice_id, job_pid] of [['a', 10], ['b', 10], ['live', 12]]) {
    events.push({ ...event, event_id: slice_id, duration_ms: 1000,
      metrics: { policy_id: 'guard:rpc_roles.worker.worktree' } });
    slices[slice_id] = { reservation: {}, claimed: true, lease: { state: 'ACTIVE', job_pid, slice_id },
      rounds: [{ turn: { preflight_event_id: slice_id } }] };
  }
  save(journal, events.map(row => JSON.stringify(row)).join('\n'));
  save(join(root, 'runs/r.json'), { run_id: 'r', instance_id: branch.instance_id,
    planned_slices: Object.keys(slices), slices });
  const { leases, runs: [run] } = await readStatus(repo);
  assert.deepEqual(leases.map(row => row.state), ['UNKNOWN', 'UNKNOWN', 'ACTIVE']);
  assert.deepEqual(run.slices.map(row => row.ended_at), [null, null, ts]);
});

test('a receipt cannot claim a foreign journal through its display path', async t => {
  const f = fixture(t);
  const { root, dir, save, branch, ts } = f;
  const other = secondRepo(f);
  save(join(other, '.git/bbx/merges/m.json'), { target_ref: branch.target_ref, instance_id: 'old',
    merged_at: ts, child_wt: join(dir, 'repo'), run_ids: [] });
  assert.deepEqual((await readStatus(other)).events, []);
  await assert.rejects(readDetail(other, 'codex:thread'), /INVALID_DETAIL/);
  const link = join(root, 'runs');
  symlinkSync(join(other, '.git/bbx/merges'), link);
  await assert.rejects(readStatus(join(dir, 'repo')), /UNSAFE_PATH/);
});

test('first publication time dates receipts without a merged_at field', async t => {
  const { root, repo, branch, save } = fixture(t);
  const path = join(root, 'merges/main.json');
  save(path, { instance_id: 'old', target_ref: branch.target_ref, run_ids: [] });
  const publication = new Date('2026-01-01T00:00:00Z');
  utimesSync(path, publication, publication);
  const status = await readStatus(repo);
  assert.equal(status.merges[0].merged_at, publication.toISOString());
  assert.equal(status.branches.find(b => b.instance_ref === 'old').merged_at, publication.toISOString());
});

test('deputy header binds by repo, branch, parent and delegation without exposing the lock', async t => {
  const { dir, root, repo, branch, ts, save } = fixture(t);
  const child = 'feat/ui--dep-d';
  save(join(root, 'delegation_branches/d.json'), { ...branch, target_ref: 'refs/heads/' + child,
    instance_id: 'deputy', gate_evidence: { ...branch.gate_evidence, instance_id: 'deputy' },
    contract: { base_ref: branch.target_ref, delegation_id: 'd' } });
  save(join(root, 'delegations/d.json'), { state: 'ACTIVE', generation: 1, delegation_id: 'd',
    child_instance_id: 'deputy', parent_instance_id: 'current', child_branch: child, parent_branch: 'feat/ui',
    created_at: branch.gate_evidence.created_at });
  const path = join(dir, '.gemini/antigravity/brain/dep/.system_generated/logs/transcript.jsonl');
  save(path, { type: 'SYSTEM_MESSAGE', created_at: ts, content: '<SYSTEM_MESSAGE>\n[Message] sender=p content=' +
    '[SUBAGENT_LOCK role=deputy branch=' + child + ' parent=feat/ui delegation=d gen=1 repo="' + repo + '" protect=secret]' });
  const stale = await fs.readFile(path, 'utf8');
  save(path, stale.trim().replace('gen=1', 'gen=2'));
  await assert.rejects(readDetail(repo, 'agy:dep'), /INVALID_DETAIL/);
  save(path, stale.trim());
  const { branches } = await readStatus(repo);
  assert.equal(branches.find(b => b.instance_ref === 'deputy').agy_lead_session_id, 'dep');
  const detail = await readDetail(repo, 'agy:dep');
  assert.deepEqual(detail.steps, []);
  assert.doesNotMatch(JSON.stringify(detail), /SUBAGENT_LOCK|secret/);
});

test('backfills round intervals from matched ledger events, ignores legacy merge review IDs, and hides deleted refs', async t => {
  const { root, repo, branch, ts, save, event, journal } = fixture(t);
  const endMs = Date.parse(ts);
  const startIso = new Date(endMs - 120000).toISOString();
  save(journal, [
    { ...event, event_id: 'evt_ok', duration_ms: 120000, metrics: { policy_id: 'guard:rpc_roles.worker.readonly' } },
    { ...event, event_id: 'evt_unk', duration_ms: 60000, metrics: { policy_id: 'guard:rpc_roles.worker.worktree' } },
  ].map(row => JSON.stringify(row)).join('\n'));
  save(join(root, 'runs/r1.json'), {
    run_id: 'r1', target_ref: branch.target_ref, instance_id: branch.instance_id, planned_slices: ['s1', 's2'],
    slices: {
      s1: { lease: null, rounds: [{ turn: { preflight_event_id: 'evt_ok', exit_code: 0 } }] },
      s2: { lease: { state: 'UNKNOWN', lease_id: 'l2', generation: 1, branch: 'feat/ui', run_id: 'r1', slice_id: 's2' },
        rounds: [{ turn: { preflight_event_id: 'evt_unk', exit_code: 1 } }] },
    },
  });
  save(join(root, 'merges/legacy.json'), { instance_id: 'legacy', target_ref: 'refs/heads/feat/legacy',
    reviews: ['rev_old_id'], run_ids: [] });
  save(join(root, 'instances/deleted.json'), { ...branch, target_ref: 'refs/heads/feat/deleted', instance_id: 'gone' });
  save(join(repo, '.git/HEAD'), 'ref: refs/heads/main');
  save(join(repo, '.git/refs/heads/feat/ui'), '0'.repeat(40));
  const status = await readStatus(repo);
  assert.equal(status.corrupt_merges, 0);
  assert.deepEqual(status.read_turns, []);
  assert.deepEqual(status.branches.map(b => b.instance_ref), ['current', 'legacy']);
  const [s1, s2] = status.runs[0].slices;
  assert.equal(s1.started_at, startIso);
  assert.equal(s1.ended_at, ts);
  assert.equal(s2.ended_at, null);
  await fs.unlink(join(repo, '.git/refs/heads/feat/ui'));
  // While s2 holds an open UNKNOWN lease, current stays visible so the lease retains branch attribution.
  assert.deepEqual((await readStatus(repo)).branches.map(b => b.instance_ref), ['current', 'legacy']);
  save(join(root, 'runs/r1.json'), {
    run_id: 'r1', target_ref: branch.target_ref, instance_id: branch.instance_id, planned_slices: ['s1', 's2'],
    slices: {
      s1: { lease: null, rounds: [{ turn: { preflight_event_id: 'evt_ok', exit_code: 0 } }] },
      s2: { lease: null, rounds: [{ turn: { preflight_event_id: 'evt_unk', exit_code: 1 } }] },
    },
  });
  save(join(root, 'runs/gone-run.json'), {
    run_id: 'gone-run', target_ref: 'refs/heads/feat/deleted', instance_id: 'gone', planned_slices: ['g1'],
    slices: { g1: { lease: null, rounds: [{ ok: false, verify: { ok: false, reason: 'VERIFY_NONZERO_EXIT' } }] } },
  });
  save(journal, jsonl([
    { ...event, event_id: 'evt_gone_fail', action: 'verify_failed', is_anomaly: true,
      metrics: { instance_id: 'gone', branch: 'feat/deleted' } },
    { ...event, event_id: 'evt_gone_gate', action: 'review_gate_failed', is_anomaly: true,
      metrics: { branch: 'feat/deleted' } },
  ]));
  const hiddenStatus = await readStatus(repo);
  assert.deepEqual(hiddenStatus.branches.map(b => b.instance_ref), ['legacy']);
  assert.deepEqual(hiddenStatus.runs, []);
  assert.deepEqual(hiddenStatus.events, []);
  assert.deepEqual(diagnostics(hiddenStatus, repo).active, []);
  save(join(repo, '.git/packed-refs'), 'a'.repeat(40) + ' refs/heads/feat/ui');
  const restoredStatus = await readStatus(repo);
  assert.deepEqual(restoredStatus.branches.map(b => b.instance_ref), ['current', 'legacy']);
  assert.deepEqual(restoredStatus.runs.map(r => r.run_id), ['r1']);
});

test('linked checkouts share discovery, journal and workspaces only with reciprocal registration', async t => {
  const f = fixture(t);
  const { repo, root, dir, save, journal, event, ts } = f;
  const linked = join(dir, 'external');
  saveLead(f, 'primary-lead');
  saveLead({ ...f, repo: linked }, 'wrong-checkout');
  const entry = join(repo, '.git/worktrees/linked');
  save(join(linked, '.git'), 'gitdir: ' + entry);
  save(join(entry, 'commondir'), '../..');
  save(join(entry, 'gitdir'), join(linked, '.git'));
  save(journal, { ...event, event_id: 'external-history', duration_ms: 1000, exit_code: 0,
    local_only: { repo: linked }, metrics: { policy_id: 'guard:rpc_roles.exec.readonly', session_id: 'external-past' } });
  const ref = { repo, repo_name: 'repo', updated_at: ts };
  assert.deepEqual(await readRepos(), [ref]);
  const primary = await readStatus(repo);
  assert.equal(primary.events.length, 1);
  assert.ok(primary.checkout_paths.includes(linked));
  assert.equal(primary.branches[0].agy_lead_session_id, 'primary-lead');
  assert.equal((await readStatus(linked)).branches[0].agy_lead_session_id, 'primary-lead');
  assert.deepEqual(await readStatus(linked), primary);
  const turn = { role: 'exec', sandbox: 'readonly', is_worker: false, repo: linked,
    session_id: 'external-live', turn_id: 'external-turn', elapsed_sec: 1 };
  const snapshots = JSON.parse(JSON.stringify([{ ref, status: primary }]));
  assert.equal(turnRepository(snapshots, turn), repo);
  assert.equal(primary.read_turns.length, 1);
  const now = Date.parse(ts);
  const { repos } = sessions(snapshots, { live_turns: [turn] }, now, now);
  assert.equal(repos.length, 1);
  const main = repos[0].leads.find(lead => !lead.name);
  assert.ok(main);
  assert.equal(main.workers.length, 2);
  assert.equal(main.workers.find(worker => worker.live)?.live, turn);
  assert.equal(main.workers.find(worker => !worker.live)?.data.workspace, linked);
  save(join(root, 'workspace_id'), 'a1b2c3d4');
  assert.ok((await readStatus(linked)).branches[0].child_wt.startsWith(join(dir, '.bbx-worktrees-a1b2c3d4/children/')));
  save(join(root, 'workspace_id'), '../escape');
  await assert.rejects(readStatus(repo), /INVALID_REPO/);
  await fs.unlink(join(root, 'workspace_id'));
  save(join(entry, 'gitdir'), join(repo, '.git'));
  await assert.rejects(readStatus(linked));
  assert.deepEqual(await readRepos(), []);
  const unlinked = await readStatus(repo);
  assert.deepEqual(unlinked.events, []);
  assert.equal(turnRepository([{ ref, status: unlinked }], turn), null);
});

test('the timeline attaches live and historical readonly turns to the registered child checkout lead', async t => {
  const f = fixture(t);
  const { repo, root, dir, branch, save, journal, event, ts } = f;
  const child = join(dir, 'linked-child');
  const entry = join(repo, '.git/worktrees/child');
  save(join(child, '.git'), 'gitdir: ' + entry);
  save(join(entry, 'commondir'), '../..');
  save(join(entry, 'gitdir'), join(child, '.git'));
  save(join(root, 'instances/ui.json'), { ...branch, gate_evidence: { ...branch.gate_evidence, child_wt: child } });
  save(journal, { ...event, event_id: 'linked-history', session_id: 'past-session', duration_ms: 1000,
    exit_code: 0, local_only: { repo: child, workspace: child },
    metrics: { policy_id: 'guard:rpc_roles.exec.readonly' } });
  const now = Date.parse(ts);
  const [ref] = await readRepos(now);
  assert.equal(ref.repo, repo);
  const status = await readStatus(repo, now);
  assert.equal(status.branches[0].child_wt, child);
  assert.equal(status.read_turns.length, 1);
  const turn = { role: 'exec', sandbox: 'readonly', is_worker: false, repo: child, workspace: child,
    repo_name: basename(child), session_id: 'live-session', turn_id: 'linked-live', elapsed_sec: 1 };
  const snapshots = JSON.parse(JSON.stringify([{ ref, status }]));
  assert.equal(turnRepository(snapshots, turn), repo);
  const { repos } = sessions(snapshots, { live_turns: [turn] }, now, now);
  const lead = repos[0].leads.find(row => row.instanceRef === branch.instance_id);
  assert.ok(lead);
  assert.match(JSON.stringify(lead), /linked-history|past-session/);
  assert.match(JSON.stringify(lead), /linked-live|live-session/);
});

test('Darwin recovers APFS spelling and historical workspace hashes without merging distinct case-sensitive repos',
  { skip: process.platform !== 'darwin' }, async t => {
    const f = fixture(t);
    const { repo, dir, event, journal, save } = f;
    const alias = join(dir, 'REPO');
    const isCaseInsensitive = Boolean(await fs.stat(alias).catch(() => null));
    if (isCaseInsensitive) {
      const child = (await readStatus(repo)).branches[0].child_wt;
      const hash = createHash('sha256').update(join(alias, '.git')).digest('hex').slice(0, 16);
      const oldChild = child.replace(/\.bbx-worktrees-\w+/, '.bbx-worktrees-' + hash);
      save(journal, [alias, repo, child, oldChild].map((rPath, i) =>
        JSON.stringify({ ...event, event_id: 'id' + i, local_only: { repo: rPath } })).join('\n'));
      assert.deepEqual((await readRepos()).map(ref => ref.repo), [repo]);
      assert.equal((await readStatus(alias)).branches[0].child_wt, child);
      assert.equal((await readStatus(repo)).events.length, 4);
    }

    // Simulate / exercise a case-sensitive volume where join(dir, 'repo') and join(dir, 'REPO') are independent repositories
    if (isCaseInsensitive) {
      const backing = secondRepo(f);
      const remap = target => {
        if (typeof target !== 'string') return target;
        if (target === alias) return backing;
        if (target.startsWith(alias + '/')) return backing + target.slice(alias.length);
        return target;
      };
      const origLstat = fs.lstat.bind(fs);
      const origRealpath = fs.realpath.bind(fs);
      const origOpen = fs.open.bind(fs);
      const origReaddir = fs.readdir.bind(fs);
      t.mock.method(fs, 'lstat', (p, ...rest) => origLstat(remap(p), ...rest));
      t.mock.method(fs, 'realpath', async (p, ...rest) => {
        const actual = await origRealpath(remap(p), ...rest);
        if (typeof p === 'string' && (p === alias || p.startsWith(alias + '/'))) {
          if (actual === backing) return alias;
          if (actual.startsWith(backing + '/')) return alias + actual.slice(backing.length);
        }
        return actual;
      });
      t.mock.method(fs, 'open', (p, ...rest) => origOpen(remap(p), ...rest));
      t.mock.method(fs, 'readdir', (p, ...rest) => origReaddir(remap(p), ...rest));
      syncBuiltinESMExports();
      t.after(() => {
        t.mock.restoreAll();
        syncBuiltinESMExports();
      });
    } else {
      mkdirSync(join(alias, '.git/objects'), { recursive: true });
      mkdirSync(join(alias, '.git/refs'), { recursive: true });
      save(join(alias, '.git/HEAD'), 'ref: refs/heads/main');
    }
    save(journal, [
      JSON.stringify({ ...event, event_id: 'cs-lower', local_only: { repo } }),
      JSON.stringify({ ...event, event_id: 'cs-upper', local_only: { repo: alias } }),
    ].join('\n'));
    assert.deepEqual((await readRepos()).map(ref => ref.repo).sort(), [alias, repo].sort());
    assert.deepEqual((await readStatus(repo)).events.map(e => e.event_id), ['cs-lower']);
    assert.deepEqual((await readStatus(alias)).events.map(e => e.event_id), ['cs-upper']);
  });

test('archive fallbacks never shadow current rows and invalid parents affect only their own branch', async t => {
  const { repo, root, save, branch } = fixture(t);
  const run = { run_id: 'r', instance_id: 'current', planned_slices: [], slices: {}, goal: 'old' };
  const child = 'feat/ui--dep-d';
  const delegation = { state: 'ACTIVE', generation: 1, delegation_id: 'd', parent_branch: 'feat/ui',
    child_branch: child, child_instance_id: 'dep', parent_instance_id: branch.instance_id };
  save(join(root, 'delegation_branches/d.json'), { ...branch, target_ref: 'refs/heads/' + child, instance_id: 'dep' });
  save(join(root, 'archive/runs/r.json'), run);
  save(join(root, 'archive/delegations/d.json'), delegation);
  const archived = await readStatus(repo);
  assert.equal(archived.runs[0].goal, 'old');
  assert.equal(archived.delegations.length, 1);
  save(join(root, 'runs/r.json'), { ...run, goal: 'live' });
  save(join(root, 'delegations/d.json'), { ...delegation, parent_branch: '../invalid' });
  const current = await readStatus(repo);
  assert.deepEqual(current.runs.map(row => row.goal), ['live']);
  assert.equal(current.delegations.length, 1);
  assert.equal(current.corrupt_branches, 1);
  assert.deepEqual(current.branches.map(b => b.branch), ['feat/ui']);
});

test('large valid runs, damaged runs and lease indexes remain independent', async t => {
  const { repo, root, save } = fixture(t);
  save(join(root, 'runs/large.json'), { run_id: 'large', instance_id: 'current', slices: {}, planned_slices: [], log: 'x'.repeat(17 * 1024 * 1024) });
  save(join(root, 'runs/bad.json'), '{');
  const huge = join(root, 'runs/huge.json');
  save(huge, '');
  await fs.truncate(huge, 64 * 1024 * 1024 + 1);
  for (const run_id of ['large', 'bad', 'huge', 'missing']) {
    save(join(root, 'leases', run_id + '+s.json'), { run_id, slice_id: 's', lease_id: 'l', state: 'ACTIVE',
      generation: 1, branch: 'feat/ui', private: 'secret' });
  }
  const status = await readStatus(repo);
  assert.equal(status.corrupt_runs, 2);
  assert.deepEqual(status.runs.map(row => row.run_id), ['large']);
  assert.deepEqual(status.leases.map(l => l.run_id).sort(), ['bad', 'huge']);
  // The damaged runs have no verifiable host PID. Both index entries remain open.
  assert.deepEqual(status.leases.map(l => l.state), ['UNKNOWN', 'UNKNOWN']);
  assert.ok(status.leases.every(l => !('private' in l)));
  assertDiagnostics(status, [
    ['CONTROL_STATE_INCOMPLETE', '无法读取批次记录 × 2', null],
    ['LEASE_UNKNOWN', 'bad/s · 宿主失联，禁止重派', null],
    ['LEASE_UNKNOWN', 'huge/s · 宿主失联，禁止重派', null],
  ]);
  assertGraphAlerts(await readTraceSnapshot(repo), [
    ['CONTROL_STATE_INCOMPLETE', 'control_state'],
    ['LEASE_UNKNOWN', 'control_state'], ['LEASE_UNKNOWN', 'control_state'],
  ], []);
});

test('ready progress, committed absorption and current verification are independent', async t => {
  const { repo, root, save, branch, ts } = fixture(t);
  const failed = { turn: { exit_code: 0 }, verify: { ok: false, reason: 'VERIFY_NONZERO_EXIT', output: 'secret' } };
  const cancel = { turn: { exit_code: 130 }, fence_ok: false };
  const slices = {
    a: { rounds: [failed] }, b: { staged_oid: 'b', rounds: [failed] },
    c: { rounds: [failed, cancel] }, d: { rounds: [{ ...cancel, pinned_oid: 'p' }] },
    e: { rounds: [{ turn: { reason: 'turn_loop_breaker', exit_code: 124 } }] },
  };
  save(join(root, 'runs/r.json'), { run_id: 'r', instance_id: 'current', slices, planned_slices: Object.keys(slices),
    partial_landed: { slice_heads: { a: 'a' } }, pending_landing: { slice_heads: { c: 'c' } } });
  const review = { verdict: 'PASS', intent_aligned: true, reviewed_sha: 'abc', round: 1, contract_version: 1, out_path: 'r' };
  const row = { ...branch, reviews: [review], gate_evidence: { ...branch.gate_evidence, review_times: { r: { ended_at: ts } } } };
  save(join(root, 'instances/ui.json'), row);
  const status = await readStatus(repo);
  const [run] = status.runs;
  assert.equal(run.ready_slices, 2);
  assert.equal(run.staged_slices, 1);
  assert.deepEqual(run.slices.map(s => s.absorbed), [true, false, false, false, false]);
  assert.deepEqual(run.slices.map(s => s.verify_ok), [false, false, null, null, null]);
  assert.equal(run.slices[2].fence_ok, null);
  assert.equal(run.slices[3].fence_ok, false);
  assert.doesNotMatch(JSON.stringify(run), /secret/);
  const snapshot = await readTraceSnapshot(repo);
  assert.equal(snapshot.raw_counts.slice_rounds, 6);
  assert.equal(snapshot.accounted_counts.slice_rounds, 6);
  assertDiagnostics(status, [
    ['HARD_EXEC_FAIL', 'VERIFY_NONZERO_EXIT', 'b'],
    ['HARD_EXEC_FAIL', 'fence_ok = false', 'd'],
    ['HARD_EXEC_FAIL', 'TURN_LOOP_BREAKER', 'e'],
  ]);
  const failure = slice => ['HARD_EXEC_FAIL', `local_gate:r:${slice}:r1`];
  assertGraphAlerts(snapshot, [failure('b'), ['SECURITY_DENY', 'local_gate:r:d:r1'], failure('e')],
    [failure('a'), failure('c')]);
  const gates = new Map(snapshot.traces.flatMap(g => g.nodes).filter(n => n.kind === 'local_gate')
    .map(n => [n.id, n.det_metrics]));
  assert.equal(gates.get('local_gate:r:b:r1').verify_reason, 'VERIFY_NONZERO_EXIT');
  assert.equal(gates.get('local_gate:r:c:r2').fence_ok, null);
  assert.equal(gates.get('local_gate:r:d:r1').fence_ok, false);
  assert.equal(gates.get('local_gate:r:e:r1').failure_class, 'TURN_LOOP_BREAKER');
  assert.ok(status.branches[0].phases.some(p => p.kind === 'wait_user'));
  save(join(root, 'instances/ui.json'), { ...row, contract_version: 2 });
  assert.ok(!(await readStatus(repo)).branches[0].phases.some(p => p.kind === 'wait_user'));
});

for (const provider of ['agy', 'codex']) {
  test(`${provider} hook denials count distinct events per host session without granting detail`, async t => {
    const f = fixture(t);
    const { repo, journal, dir, ts, save } = f;
    const id = 'host-one';
    if (provider === 'codex') rollout(f, id, [['private', 'not-authorized']]);
    else save(join(dir, '.gemini/antigravity/brain', id, '.system_generated/logs/transcript.jsonl'),
      { type: 'USER_INPUT', created_at: ts, content: 'not-authorized' });
    const deny = (event_id, conversation_id) => ({ provider, ts, event_id,
      component: provider === 'agy' ? 'runtime_hook' : 'codex_hook', action: 'pre_tool_deny',
      is_anomaly: true, anomaly_type: 'SUBAGENT_GUARD_DENY', exit_code: 2,
      local_only: { repo, workspace: repo, conversation_id }, metrics: {} });
    const events = [deny('one', id), deny('different', 'host-two'), deny('two', id), deny('three', id), deny('four', id)];
    for (const length of [1, 3, 4, 5]) {
      save(journal, jsonl(events.slice(0, length)));
      const status = await readStatus(repo);
      assert.equal(status.events.length, length);
      assert.ok(status.events.every(e => /^[0-9a-f]{64}$/.test(e.session_ref)));
      const expected = length >= 4 ? ['SECURITY_DENY'] : [];
      assert.deepEqual(diagnostics(status, repo).active.map(a => a.code), expected);
      const snapshot = await readTraceSnapshot(repo);
      assert.deepEqual(snapshot.alerts.active.map(a => a.code), expected);
      assert.deepEqual(snapshot.alerts.closed, []);
    }
    await assert.rejects(readDetail(repo, `${provider}:${id}`), /INVALID_DETAIL/);
  });
}

test('a finished blocked worker fails the status projection until a successful rework', async t => {
  const { repo, root, branch, save, ts } = fixture(t);
  const path = join(root, 'runs/blocked.json');
  const blocked = { state: 'finished', ok: false, started_at: ts, ended_at: ts,
    turn: { ok: true, exit_code: 0, worker_state: 'blocked' } };
  const write = rounds => save(path, { run_id: 'blocked', instance_id: branch.instance_id,
    target_ref: branch.target_ref, planned_slices: ['s'], slices: { s: { rounds } } });
  write([blocked]);
  const status = await readStatus(repo);
  const [slice] = status.runs[0].slices;
  assert.deepEqual([slice.verify_ok, slice.verify_reason], [false, 'WORKER_NOT_COMPLETED']);
  assert.equal((await readDetail(repo, 'slice:blocked/s/1')).local_verify, null);
  const before = await readTraceSnapshot(repo);
  const node = 'local_gate:blocked:s:r1';
  const expected = [['UNRESOLVED_BLOCK', node]];
  assertGraphAlerts(before, expected, []);
  const repaired = { state: 'finished', ok: true, started_at: ts, ended_at: ts,
    turn: { ok: true, exit_code: 0, worker_state: 'completed' }, fence_ok: true, verify: { ok: true } };
  write([blocked, repaired]);
  const [run] = (await readStatus(repo)).runs;
  assert.deepEqual(run.worker_rounds.map(row => row.round), [1, 2]);
  assert.equal(run.slices[0].verify_ok, true);
  assertGraphAlerts(await readTraceSnapshot(repo), [], expected);
});

test('one lease fence audit follows its failed round into closed alerts after rework lands', async t => {
  const { repo, root, journal, save, ts, branch } = fixture(t);
  const identity = { run_id: 'fence', slice_id: 's', instance_id: branch.instance_id, branch: 'feat/ui' };
  const ticket = { ...identity, lease_id: 'first-ticket', generation: 1 };
  const failed = { lease_id: ticket.lease_id, generation: 1, started_at: ts, ended_at: ts,
    ok: false, fence_ok: false, turn: { exit_code: 0 } };
  const audit = { ts, event_id: 'fence-audit', component: 'worktree_occ', action: 'verify_failed',
    is_anomaly: true, anomaly_type: 'GIT_FENCE_DENY', exit_code: 1, lease_id: ticket.lease_id,
    local_only: { repo }, metrics: ticket };
  save(journal, audit);
  const run = { run_id: 'fence', target_ref: branch.target_ref, instance_id: branch.instance_id, planned_slices: ['s'] };
  const path = join(root, 'runs/fence.json');
  save(path, { ...run, slices: { s: { generation: 1, rounds: [failed],
    lease: { ...ticket, state: 'ESCALATED', detail: 'GIT_FENCE_DENY' } } } });
  const expected = [['SECURITY_DENY', 'local_gate:fence:s:r1']];
  const status = await readStatus(repo);
  assert.deepEqual(status.runs[0].worker_rounds[0].audit_event_ids, [audit.event_id]);
  assert.deepEqual(diagnostics(status, repo).active.map(a => a.code), ['SECURITY_DENY']);
  assertGraphAlerts(await readTraceSnapshot(repo), expected, []);
  const landed_oid = 'a'.repeat(40);
  const repaired = { lease_id: 'next-ticket', generation: 2, ok: true, fence_ok: true, pinned_oid: landed_oid,
    started_at: ts, ended_at: ts, verify: { ok: true }, turn: { exit_code: 0 } };
  save(path, { ...run, slices: { s: { generation: 2, rounds: [failed, repaired],
    lease: { ...identity, generation: 2, lease_id: repaired.lease_id, state: 'ABSORBED' } } },
    landed: { lease_id: repaired.lease_id, landed_oid, slice_heads: { s: landed_oid }, landed_at: ts } });
  const after = await readStatus(repo);
  assert.deepEqual(after.runs[0].worker_rounds.map(r => r.audit_event_ids), [[audit.event_id], []]);
  assert.deepEqual(diagnostics(after, repo).active, []);
  const snapshot = await readTraceSnapshot(repo);
  assertGraphAlerts(snapshot, [], expected);
  assert.equal(snapshot.accounted_counts.ledger_events, 1);
});

test('replay escalations require the matching candidate and preserve absent verification timings', async t => {
  const { repo, root, branch, save } = fixture(t);
  const candidate = 'a'.repeat(40);
  const row = { ok: true, generation: 1, lease_id: 'ticket', head_sha: candidate, fence_ok: true, verify: { ok: true } };
  const lease = { run_id: 'replay', slice_id: 's', instance_id: branch.instance_id, branch: 'feat/ui',
    generation: 1, lease_id: row.lease_id, state: 'ESCALATED', candidate_oid: candidate };
  async function joins(detail, candidate_oid = candidate) {
    save(join(root, 'runs/replay.json'), { run_id: 'replay', instance_id: branch.instance_id, planned_slices: ['s'],
      slices: { s: { generation: 1, rounds: [row], lease: { ...lease, detail, candidate_oid } } } });
    const snapshot = await readTraceSnapshot(repo);
    return snapshot.traces.flatMap(g => g.nodes).filter(n => n.kind === 'join_gate');
  }
  for (const reason of ['BATCH_CONFLICT', 'EMPTY_DELTA', 'API_PIN_DRIFT', 'CANDIDATE_REBUILD_REQUIRED']) {
    const gates = await joins(reason);
    assert.equal(gates.length, 1, reason);
    assert.ok(JSON.stringify(gates[0]).includes(reason));
    assert.equal(gates[0].det_metrics.exec_ms, null);
  }
  assert.deepEqual(await joins('EMPTY_DELTA', 'b'.repeat(40)), []);
  assert.deepEqual(await joins('VERIFY_TIMEOUT'), []);
});

test('journal resumes closed records, isolates derived references and rescans replacements at the cursor', async t => {
  const { repo, root, journal, event, save, ts } = fixture(t);
  const now = Date.parse(ts);
  const gate = JSON.stringify({ ...event, action: 'review_gate_failed', metrics: { branch: 'feat/ui', denial_rules: ['rule'] } });
  save(journal, gate + '\n{');
  const first = await readJournal(now);
  const ids = ledger => ledger.facts.map(f => f.payload.event_id);
  assert.equal(first.corrupt.events, 1);
  assert.equal(first.facts[0].kind, 'ledger_occ_op');
  assert.ok(Object.isFrozen(first.facts[0]) && Object.isFrozen(first.facts[0].payload.metrics.denial_rules));
  assert.equal((await readStatus(repo, now, first)).events[0].instance_ref, 'current');
  assert.equal(first.facts[0].payload.instance_id, null);
  // Same-name --reset recreation after event.ts must keep pre-recreation event unattributed
  save(join(root, 'instances/ui.json'), {
    target_ref: 'refs/heads/feat/ui', instance_id: 'recreated', contract_version: 1,
    gate_evidence: { instance_id: 'recreated', created_at: new Date(now + 5000).toISOString() },
    contract: { base_ref: 'refs/heads/main' },
  });
  assert.equal((await readStatus(repo, now, first)).events[0].instance_ref, null);
  // Ambiguous same-name instances (e.g. undated legacy receipt alongside active instance) stay unattributed
  save(join(root, 'instances/ui.json'), {
    target_ref: 'refs/heads/feat/ui', instance_id: 'current', contract_version: 1,
    gate_evidence: { instance_id: 'current', created_at: new Date(now - 60000).toISOString() },
    contract: { base_ref: 'refs/heads/main' },
  });
  save(join(root, 'merges/legacy-ui.json'), {
    instance_id: 'legacy-ui', target_ref: 'refs/heads/feat/ui', reviews: [], run_ids: [],
    merged_at: new Date(now + 1000).toISOString(),
  });
  assert.equal((await readStatus(repo, now, first)).events[0].instance_ref, null);
  await fs.unlink(join(root, 'merges/legacy-ui.json'));
  await fs.appendFile(journal, JSON.stringify({ ...event, event_id: 'next' }));
  assert.deepEqual(ids(await readJournal(now)), ['e']);
  await fs.appendFile(journal, '\n');
  const next = await readJournal(now);
  assert.equal(next.facts[0], first.facts[0]);
  assert.deepEqual(ids(next), ['e', 'next']);
  assert.equal(next.corrupt.events, 1);
  save(journal, jsonl([1, 2, 3].map(i => ({ ...event, event_id: 'other' + i }))));
  assert.deepEqual(ids(await readJournal(now)), ['other1', 'other2', 'other3']);
  save(journal, event);
  const reset = await readJournal(now);
  assert.equal(reset.corrupt.events, 0);
  assert.deepEqual(ids(reset), ['e']);
  assert.deepEqual(ids(await readJournal(now + (RETENTION_DAYS - 1) * 86400000)), ['e']);
  assert.deepEqual(ids(await readJournal(now + RETENTION_DAYS * 86400000)), []);
});

test('in-flight transcript prelude is provisional and only closed steps authorize detail', async t => {
  const { repo, dir, save, ts } = fixture(t);
  const path = join(dir, '.gemini/antigravity/brain/lead/.system_generated/logs/transcript.jsonl');
  const row = content => JSON.stringify({ type: 'USER_INPUT', created_at: ts, content });
  save(path, row('prepare'));
  const lock = row('[SUBAGENT_LOCK role=squad_lead branch=feat/ui repo="' + repo + '"]');
  await fs.appendFile(path, lock);
  assert.equal((await readStatus(repo)).branches[0].agy_lead_session_id, undefined);
  await fs.appendFile(path, '\n');
  assert.equal((await readStatus(repo)).branches[0].agy_lead_session_id, 'lead');
  const oversized = JSON.stringify({ type: 'PLANNER_RESPONSE', created_at: ts, step_index: 1, content: 'x'.repeat(1024 * 1024) });
  const response = JSON.stringify({ type: 'PLANNER_RESPONSE', created_at: ts, step_index: 2, content: 'last' });
  await fs.appendFile(path, oversized + '\n' + response + '\n' + row('unfinished'));
  const detail = await readDetail(repo, 'agy:lead');
  assert.equal(detail.truncated, true);
  assert.deepEqual(detail.steps.map(s => s.summary), ['prepare', '队长会话绑定', '中间记录已省略', 'last']);
  save(path, row('prepare') + '\n' + JSON.stringify({ type: 'PLANNER_RESPONSE' }) + '\n' + lock);
  await assert.rejects(readDetail(repo, 'agy:lead'), /INVALID_DETAIL/);
});

test('a receipt-free CLI status query outside a locked checkout revokes transcript body access', async t => {
  const f = fixture(t);
  const { repo, dir, save, ts } = f;
  const foreign = secondRepo(f);
  const path = join(dir, '.gemini/antigravity/brain/cli-owner/.system_generated/logs/transcript.jsonl');
  const rows = [
    { type: 'USER_INPUT', created_at: ts, content: `[SUBAGENT_LOCK role=squad_lead branch=feat/ui repo="${repo}"]` },
    { type: 'PLANNER_RESPONSE', created_at: ts, step_index: 1, content: 'private-local-body' },
  ];
  save(path, jsonl(rows));
  assert.match(JSON.stringify(await readDetail(repo, 'agy:cli-owner')), /private-local-body/);
  for (const target of [foreign, '$UNRESOLVED_REPOSITORY']) {
    save(path, jsonl([...rows,
      { type: 'PLANNER_RESPONSE', created_at: ts, step_index: 2, content: 'private-status-request',
        tool_calls: [{ name: 'run_command', args: { CommandLine: JSON.stringify(`bbx status ${target}`),
          Cwd: JSON.stringify(repo) } }] },
      { type: 'GENERIC', created_at: ts, content: 'private-foreign-status' },
      { type: 'PLANNER_RESPONSE', created_at: ts, step_index: 3, content: 'private-status-analysis' },
    ]));
    const detail = await readDetail(repo, 'agy:cli-owner');
    assert.doesNotMatch(JSON.stringify(detail), /private-|UNRESOLVED_REPOSITORY/);
  }
});

test('deduplicated AGY pointers recover only independently verified local tool summaries', async t => {
  const f = fixture(t);
  const { repo, dir, save, ts, journal, event, branch } = f;
  const workspace = secondRepo(f);
  const conversation_id = 'shared-coordinator';
  const path = join(dir, '.gemini/antigravity/brain', conversation_id, '.system_generated/logs/transcript.jsonl');
  const pointer = (event_id, tool_name) => ({ ts, event_id, provider: 'agy', component: 'runtime_hook',
    action: 'post_tool_bbx', exit_code: 0, local_only: { repo, workspace, conversation_id },
    metrics: { tool_name, target_known: true } });
  const original = { ...event, event_id: 'original-exec', turn_started: true,
    exit_code: 0, local_only: { repo }, metrics: { ...event.metrics, session_id: 'local-exec', turn_id: 'local-turn',
      policy_id: 'guard:rpc_roles.exec.readonly' } };
  save(journal, jsonl([original, pointer('branch-pointer', 'bbx_branch'), pointer('exec-pointer', 'bbx_exec')]));
  const call = (step_index, name, result) => [
    { type: 'PLANNER_RESPONSE', step_index, created_at: ts, content: 'private-planner-body',
      tool_calls: [{ name: 'call_mcp_tool', args: { ServerName: '"bbx"', ToolName: JSON.stringify(name),
        Arguments: JSON.stringify({ repo }) } }] },
    { type: 'GENERIC', created_at: ts, content: JSON.stringify(result) },
  ];
  const write = (instance_id, preflight_event_id) => save(path, jsonl([
    { type: 'USER_INPUT', created_at: ts, content: 'private-workspace-body' },
    ...call(1, 'bbx_branch', { instance_id }),
    ...call(2, 'bbx_exec', { preflight_event_id, session_id: 'local-exec' }),
  ]));
  const read = async () => JSON.stringify((await readDetail(repo, `agy:${conversation_id}`)).steps);
  write(branch.instance_id, original.event_id);
  const verified = await read();
  assert.match(verified, /bbx_branch/);
  assert.match(verified, /bbx_exec/);
  assert.doesNotMatch(verified, /private-/);
  write('unrelated-instance', original.event_id);
  const unmatched = await read();
  assert.doesNotMatch(unmatched, /bbx_branch|private-/);
  assert.match(unmatched, /bbx_exec/);
  write(branch.instance_id, 'unrelated-event');
  const unknown = await read();
  assert.match(unknown, /bbx_branch/);
  assert.doesNotMatch(unknown, /bbx_exec|private-/);
});
