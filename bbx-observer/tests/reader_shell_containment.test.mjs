import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdirSync, symlinkSync, utimesSync } from 'node:fs';
import { basename, join } from 'node:path';
import { createHash } from 'node:crypto';
import { readDetail, readStatus, readTraceReplay } from '../reader.mjs';
import { createTraceCaches, ingestAgySteps } from '../traces.mjs';
import { auditReplay } from '../cli.mjs';
import { fixture } from './fixture.mjs';
import { sessions } from '../public/timeline.mjs';
import { jsonl, agyResponse } from './reader_helpers.mjs';

test('end-to-end squad lead preserves prose across published release symlink and bbx_delegate open while shell reads and nested git repos revoke prose', async t => {
  const f = fixture(t);
  const { dir, repo, root, journal, save, branch, ts } = f;
  const at = n => new Date(Date.parse(ts) + n * 1000).toISOString();
  const foreignRepo = join(dir, 'repo-b');
  save(join(repo, 'README.md'), '# repo A');
  save(join(repo, 'sub/note.txt'), 'local note');
  save(join(repo, 'sub/filter.jq'), '.ok');
  save(join(foreignRepo, 'secret.txt'), 'SIBLING_SHELL_SECRET_BODY');
  save(join(foreignRepo, 'secret.json'), '{"secret":"SIBLING_SHELL_SECRET_BODY"}');

  // Same-repo registered worktree nested inside repo vs independent nested Git repo A/vendor/nested-b
  const sameRepoWt = join(repo, 'nested-wt');
  const wtAdmin = join(repo, '.git/worktrees/nested-wt');
  mkdirSync(sameRepoWt, { recursive: true });
  mkdirSync(wtAdmin, { recursive: true });
  save(join(wtAdmin, 'commondir'), '../..');
  save(join(wtAdmin, 'gitdir'), join(sameRepoWt, '.git'));
  save(join(sameRepoWt, '.git'), `gitdir: ${wtAdmin}`);
  save(join(sameRepoWt, 'wt-local.txt'), 'WT_LOCAL_CONTENT');

  const nestedForeign = join(repo, 'vendor/nested-b');
  save(join(repo, 'vendor/local-notes/guide.txt'), 'LOCAL_VENDOR_GUIDE');
  mkdirSync(join(nestedForeign, '.git/objects'), { recursive: true });
  mkdirSync(join(nestedForeign, '.git/refs'), { recursive: true });
  save(join(nestedForeign, '.git/HEAD'), 'ref: refs/heads/main');
  save(join(nestedForeign, 'vendor-secret.txt'), 'NESTED_GIT_VENDOR_SECRET');

  // Published release symlink layout (scripts/publish-release.sh:417-424)
  const snapSha = 'c'.repeat(40);
  const releasesDir = join(dir, '.gemini-codex-runs/releases');
  save(join(releasesDir, snapSha, 'bbx-conductor/rules/WORKFLOWS.md'), '# Published BBX Workflows');
  symlinkSync(join(releasesDir, snapSha), join(releasesDir, 'current'));
  mkdirSync(join(dir, '.gemini/config/plugins'), { recursive: true });
  symlinkSync(join(releasesDir, 'current/bbx-conductor'), join(dir, '.gemini/config/plugins/bbx-conductor'));
  const publishedWorkflows = join(dir, '.gemini/config/plugins/bbx-conductor/rules/WORKFLOWS.md');

  // Real OCC delegation + deputy child snapshot
  const deputyInstanceId = 'cinst_dep_search_1';
  const delegationId = 'del_dep_search_1';
  save(join(root, 'delegation_branches/ui--dep-search.json'), {
    target_ref: 'refs/heads/feat/ui--dep-search', instance_id: deputyInstanceId, contract_version: 1,
    gate_evidence: { instance_id: deputyInstanceId, created_at: at(2) },
    contract: { base_ref: 'refs/heads/feat/ui', delegation_id: delegationId },
  });
  save(join(root, `delegations/${delegationId}.json`), {
    delegation_id: delegationId, generation: 1, state: 'ACTIVE',
    parent_branch: 'feat/ui', parent_instance_id: branch.instance_id, parent_contract_version: 1,
    child_branch: 'feat/ui--dep-search', child_instance_id: deputyInstanceId,
    created_ts: Date.parse(at(2)) / 1000, updated_ts: Date.parse(at(2)) / 1000,
    open_child_leases: 0, unknown_child_leases: 0,
  });

  // 1. Authenticated Squad Lead reading published WORKFLOWS.md + registered nested worktree + calling bbx_delegate open
  const leadId = 'c0000000-0000-4000-8000-000000000401';
  const leadPath = join(dir, `.gemini/antigravity/brain/${leadId}/.system_generated/logs/transcript.jsonl`);
  save(leadPath, jsonl([
    { type: 'USER_INPUT', created_at: at(0),
      content: `[SUBAGENT_LOCK role=squad_lead branch=feat/ui repo=${repo} protect=AGENTS.md]` },
    { type: 'PLANNER_RESPONSE', created_at: at(1), step_index: 1, content: 'LEAD_READ_PUBLISHED_WORKFLOWS_PROSE',
      tool_calls: [
        { id: 'lw1', name: 'read_file', arguments: JSON.stringify({ Path: publishedWorkflows }) },
        { id: 'lw2', name: 'read_file', arguments: JSON.stringify({ Path: join(sameRepoWt, 'wt-local.txt') }) },
      ] },
    { type: 'GENERIC', created_at: at(1), tool_call_id: 'lw1', content: '# Published BBX Workflows' },
    { type: 'GENERIC', created_at: at(1), tool_call_id: 'lw2', content: 'WT_LOCAL_CONTENT' },
    { type: 'PLANNER_RESPONSE', created_at: at(2), step_index: 2, content: 'LEAD_DELEGATE_OPEN_PROSE',
      tool_calls: [{ id: 'ld2', name: 'call_mcp_tool', arguments: JSON.stringify({
        ServerName: 'bbx-runtime_bbx', ToolName: 'bbx_delegate',
        Arguments: JSON.stringify({
          repo, action: 'open', branch: 'feat/ui', deputy_id: 'search', allow: ['src/search.mjs'], goal: 'g', gate: 'true',
        }),
      }) }] },
    { type: 'GENERIC', created_at: at(2), tool_call_id: 'ld2', content: JSON.stringify({
      ok: true, preflight_event_id: 'evt_real_del_open', delegation_id: delegationId,
      parent_branch: 'feat/ui', parent_instance_id: branch.instance_id, parent_contract_version: 1,
      child_branch: 'feat/ui--dep-search', child_instance_id: deputyInstanceId, generation: 1, state: 'ACTIVE',
    }) },
    { type: 'PLANNER_RESPONSE', created_at: at(3), step_index: 3, content: 'LEAD_POST_DELEGATE_LOCAL_SHELL_PROSE',
      tool_calls: [{ id: 'ls3', name: 'run_command', arguments: JSON.stringify({
        CommandLine: 'cd sub && cat -n note.txt && cd .. && grep -n repo README.md && rg -n LOCAL_VENDOR_GUIDE vendor/local-notes',
      }) }] },
    { type: 'GENERIC', created_at: at(3), tool_call_id: 'ls3', content: '1\tlocal note\n1:# repo A\nvendor/local-notes/guide.txt:1:LOCAL_VENDOR_GUIDE' },
  ]));

  // 2. Coordinator using a local jq filter to read a sibling repo-b file from repo A
  const shellCoordId = 'c0000000-0000-4000-8000-000000000402';
  const shellCoordPath = join(dir, `.gemini/antigravity/brain/${shellCoordId}/.system_generated/logs/transcript.jsonl`);
  save(shellCoordPath, jsonl([
    { type: 'USER_INPUT', created_at: at(0), content: 'SHELL_COORD_PRIVATE_PROMPT' },
    { type: 'PLANNER_RESPONSE', created_at: at(1), step_index: 1, content: 'SHELL_COORD_STEP1_PROSE',
      tool_calls: [{ id: 'sb1', name: 'bbx_branch', arguments: JSON.stringify({
        repo, branch: 'feat/ui', gate: 'true', goal: 'g',
      }) }] },
    { type: 'GENERIC', created_at: at(1), tool_call_id: 'sb1', content: JSON.stringify({
      ok: true, branch: 'feat/ui', target_ref: branch.target_ref, instance_id: branch.instance_id, contract_version: 1,
    }) },
    { type: 'PLANNER_RESPONSE', created_at: at(2), step_index: 2, content: 'SHELL_COORD_READ_B_PROSE',
      tool_calls: [{ id: 'sc2a', name: 'run_command', arguments: JSON.stringify({
        CommandLine: `jq -f sub/filter.jq "${join(foreignRepo, 'secret.json')}"`,
      }) }] },
    { type: 'GENERIC', created_at: at(2), tool_call_id: 'sc2a', content: '"SIBLING_SHELL_SECRET_BODY"' },
  ]));

  // 3. Coordinator recursively searching parent vendor/ directory containing both vendor/local-notes and independent nested Git repo vendor/nested-b
  const nestedCoordId = 'c0000000-0000-4000-8000-000000000403';
  const nestedCoordPath = join(dir, `.gemini/antigravity/brain/${nestedCoordId}/.system_generated/logs/transcript.jsonl`);
  save(nestedCoordPath, jsonl([
    { type: 'USER_INPUT', created_at: at(0), content: 'NESTED_COORD_PRIVATE_PROMPT' },
    { type: 'PLANNER_RESPONSE', created_at: at(1), step_index: 1, content: 'NESTED_COORD_STEP1_PROSE',
      tool_calls: [{ id: 'nb1', name: 'bbx_branch', arguments: JSON.stringify({
        repo, branch: 'feat/ui', gate: 'true', goal: 'g',
      }) }] },
    { type: 'GENERIC', created_at: at(1), tool_call_id: 'nb1', content: JSON.stringify({
      ok: true, branch: 'feat/ui', target_ref: branch.target_ref, instance_id: branch.instance_id, contract_version: 1,
    }) },
    { type: 'PLANNER_RESPONSE', created_at: at(2), step_index: 2, content: 'NESTED_COORD_READ_VENDOR_PROSE',
      tool_calls: [{ id: 'nr2', name: 'run_command', arguments: JSON.stringify({
        CommandLine: 'rg -n SECRET vendor',
      }) }] },
    { type: 'GENERIC', created_at: at(2), tool_call_id: 'nr2', content: 'vendor/nested-b/vendor-secret.txt:1:NESTED_GIT_VENDOR_SECRET' },
  ]));

  const workspaceHash = createHash('sha256').update(repo).digest('hex');
  const repoDigest = workspaceHash.slice(0, 12);
  // Exact production fact_ledger delegate_open shape omits correlation_id and retains only workspace_hash
  save(journal, jsonl([
    { event_id: 'evt_real_del_open', ts: at(2), ts_minute: at(2).slice(0, 16) + 'Z',
      repo_hash: 'repo_' + repoDigest, component: 'worktree_occ', action: 'delegate_open',
      exit_code: 0, duration_ms: 11, is_anomaly: false, anomaly_type: 'NONE',
      local_only: { workspace_hash: workspaceHash } },
    { event_id: 'evt_lead_ptr', ts: at(2), component: 'runtime_hook', action: 'post_tool_bbx',
      idempotency_key: `sess_ptr_${leadId}_${repoDigest}`, exit_code: 0, is_anomaly: false, anomaly_type: 'NONE',
      local_only: { repo, workspace: repo, conversation_id: leadId, transcript_path: leadPath, raw_diag: '' } },
    { event_id: 'evt_shell_hook', ts: at(1), component: 'runtime_hook', action: 'post_tool_bbx',
      exit_code: 0, is_anomaly: false, anomaly_type: 'NONE',
      local_only: { repo, workspace: repo, conversation_id: shellCoordId, transcript_path: shellCoordPath, raw_diag: '' } },
    { event_id: 'evt_nested_hook', ts: at(1), component: 'runtime_hook', action: 'post_tool_bbx',
      exit_code: 0, is_anomaly: false, anomaly_type: 'NONE',
      local_only: { repo, workspace: repo, conversation_id: nestedCoordId, transcript_path: nestedCoordPath, raw_diag: '' } },
    agyResponse(repo, leadId, 1, at(1), 15),
    agyResponse(repo, leadId, 2, at(2), 18),
    agyResponse(repo, leadId, 3, at(3), 14),
    agyResponse(repo, shellCoordId, 1, at(1), 10),
    agyResponse(repo, shellCoordId, 2, at(2), 12),
    agyResponse(repo, nestedCoordId, 1, at(1), 11),
    agyResponse(repo, nestedCoordId, 2, at(2), 13),
  ]));

  const replay = await readTraceReplay(repo, Date.parse(at(10)));
  assert.equal(auditReplay(replay).dual_bill_ok, true);

  // Squad lead keeps lock attribution and full prose across all 3 steps (published symlink + delegate open + local relative cd/cat)
  const leadSteps = replay.linked.steps.filter(s => s.conv_id === leadId).sort((a, b) => a.step_index - b.step_index);
  assert.equal(leadSteps.length, 3);
  assert.ok(leadSteps.every(s => s.trace_id === `tree:${branch.instance_id}` && s.lead === true && !s.boundary));
  const leadDetail = await readDetail(repo, `agy:${leadId}`);
  assert.match(JSON.stringify(leadDetail), /LEAD_READ_PUBLISHED_WORKFLOWS_PROSE/);
  assert.match(JSON.stringify(leadDetail), /LEAD_DELEGATE_OPEN_PROSE/);
  assert.match(JSON.stringify(leadDetail), /LEAD_POST_DELEGATE_LOCAL_SHELL_PROSE/);

  // Shell foreign read revokes whole-session prose on shellCoordId
  const shellDetail = await readDetail(repo, `agy:${shellCoordId}`);
  assert.deepEqual(shellDetail.steps.map(s => [s.step_index, s.summary]), [[1, 'bbx_branch']]);
  assert.doesNotMatch(JSON.stringify(shellDetail), /SHELL_COORD_PRIVATE_PROMPT|SHELL_COORD_READ_B_PROSE|SIBLING_SHELL_SECRET_BODY/);

  // Nested independent .git repo read revokes whole-session prose on nestedCoordId
  const nestedDetail = await readDetail(repo, `agy:${nestedCoordId}`);
  assert.deepEqual(nestedDetail.steps.map(s => [s.step_index, s.summary]), [[1, 'bbx_branch']]);
  assert.doesNotMatch(JSON.stringify(nestedDetail), /NESTED_COORD_PRIVATE_PROMPT|NESTED_COORD_READ_VENDOR_PROSE|NESTED_GIT_VENDOR_SECRET/);
});

test('delayed land-batch more than 6h after batch creation preserves active branch visibility via file mtime while keeping DAG created_at', async t => {
  const f = fixture(t);
  const { repo, root, journal, save, branch } = f;
  const nowMs = Date.now();
  const createdTs = new Date(nowMs - 8 * 3600 * 1000).toISOString();
  const workerEndTs = new Date(nowMs - 7.5 * 3600 * 1000).toISOString();
  const landedTs = new Date(nowMs - 60 * 1000).toISOString();

  save(join(repo, '.git/refs/heads/feat/ui'), 'a'.repeat(40));
  save(join(root, 'instances/ui.json'), {
    ...branch,
    gate_evidence: { instance_id: branch.instance_id, created_at: createdTs },
  });
  const runPath = join(root, 'runs/delayed-land.json');
  save(runPath, {
    run_id: 'delayed-land', instance_id: branch.instance_id, target_ref: branch.target_ref,
    created_at: createdTs, goal: 'delayed publication', planned_slices: ['s1'],
    slices: {
      s1: {
        rounds: [{
          round_id: 'r1', generation: 1, dispatch_kind: 'worker', state: 'finished', ok: true, fence_ok: true,
          started_at: createdTs, ended_at: workerEndTs, pinned_oid: 'a'.repeat(40),
          verify: { ok: true, exec_ms: 4 },
        }],
      },
    },
    landed: {
      mode: 'full', landed_oid: 'a'.repeat(40), landed_at: landedTs,
      slice_heads: { s1: 'a'.repeat(40) },
    },
  });
  const landedDate = new Date(landedTs);
  utimesSync(runPath, landedDate, landedDate);
  // Production land-batch ledger event carries no instance_id
  save(journal, jsonl([
    { event_id: 'evt_land_delayed', ts: landedTs, component: 'worktree_occ', action: 'land_batch',
      exit_code: 0, duration_ms: 15, is_anomaly: false, anomaly_type: 'NONE',
      local_only: { repo, workspace: repo }, metrics: { run_id: 'delayed-land' } },
  ]));

  const status = await readStatus(repo, nowMs);
  const runSummary = status.runs.find(r => r.run_id === 'delayed-land');
  assert.ok(runSummary);
  assert.equal(runSummary.updated_at, landedTs);
  assert.equal(runSummary.last_event, 'batch_landed');

  const ref = { repo, repo_name: basename(repo), updated_at: landedTs };
  const view = sessions([{ ref, status }], null, nowMs, nowMs);
  assert.equal(view.repos.length, 1);
  assert.ok(view.repos[0].leads.some(l => l.name === 'feat/ui'), 'recently landed branch must stay visible in timeline');

  const replay = await readTraceReplay(repo, nowMs);
  assert.equal(auditReplay(replay).dual_bill_ok, true);
});

test('sequential git -C revokes nested-repo GENERIC prose and dual-tree parallel bbx_wait bills once with both tree refs', async t => {
  const f = fixture(t);
  const { dir, repo, root, journal, save, ts, branch } = f;
  const at = n => new Date(Date.parse(ts) + n * 1000).toISOString();
  const foreignRepo = join(dir, 'repo-foreign');
  mkdirSync(foreignRepo, { recursive: true });

  // Local nested subdirectory vs vendor/nested-b independent Git repo (with NO top-level repo/nested-b!)
  save(join(repo, 'sub/inner/local.txt'), 'local file');
  const nestedRepo = join(repo, 'vendor/nested-b');
  mkdirSync(join(nestedRepo, '.git/objects'), { recursive: true });
  mkdirSync(join(nestedRepo, '.git/refs'), { recursive: true });
  save(join(nestedRepo, '.git/HEAD'), 'ref: refs/heads/main');
  save(join(nestedRepo, 'secret.txt'), 'NESTED_B_SECRET');

  // Active delivery tree 1 (feat/ui, instance_id: branch.instance_id = 'current') + tree 2 (feat/api, instance_id: 'inst-api')
  save(join(repo, '.git/refs/heads/feat/ui'), 'a'.repeat(40));
  save(join(repo, '.git/refs/heads/feat/api'), 'b'.repeat(40));
  save(join(root, 'instances/api.json'), {
    instance_id: 'inst-api', target_ref: 'refs/heads/feat/api', contract_version: 1,
    contract: { base_ref: 'refs/heads/main', goal: 'api tree' },
    gate_evidence: { instance_id: 'inst-api', created_at: at(0) },
    reviews: [],
  });
  const ticketUi = { instance_id: branch.instance_id, run_id: 'run-ui', slice_id: 's-ui', lease_id: 'lease-ui', generation: 1 };
  const ticketApi = { instance_id: 'inst-api', run_id: 'run-api', slice_id: 's-api', lease_id: 'lease-api', generation: 1 };
  save(join(root, 'runs/run-ui.json'), {
    run_id: 'run-ui', instance_id: branch.instance_id, target_ref: branch.target_ref, created_at: at(1),
    planned_slices: ['s-ui'], slices: { 's-ui': { generation: 1, lease: { ...ticketUi, state: 'ACTIVE' }, rounds: [] } },
  });
  save(join(root, 'runs/run-api.json'), {
    run_id: 'run-api', instance_id: 'inst-api', target_ref: 'refs/heads/feat/api', created_at: at(1),
    planned_slices: ['s-api'], slices: { 's-api': { generation: 1, lease: { ...ticketApi, state: 'ACTIVE' }, rounds: [] } },
  });

  // 1. Coordinator running sequential git -C sub -C inner status (same repo -> full prose retained)
  const localGitId = 'c0000000-0000-4000-8000-000000000501';
  const localGitPath = join(dir, `.gemini/antigravity/brain/${localGitId}/.system_generated/logs/transcript.jsonl`);
  save(localGitPath, jsonl([
    { type: 'USER_INPUT', created_at: at(0), content: 'LOCAL_SEQ_GIT_PROMPT' },
    { type: 'PLANNER_RESPONSE', created_at: at(1), step_index: 1, content: 'LOCAL_SEQ_GIT_STEP1',
      tool_calls: [{ id: 'lg1', name: 'bbx_branch', arguments: JSON.stringify({
        repo, branch: 'feat/ui', gate: 'true', goal: 'g',
      }) }] },
    { type: 'GENERIC', created_at: at(1), tool_call_id: 'lg1', content: JSON.stringify({
      ok: true, branch: 'feat/ui', target_ref: branch.target_ref, instance_id: branch.instance_id, contract_version: 1,
    }) },
    { type: 'PLANNER_RESPONSE', created_at: at(2), step_index: 2, content: 'LOCAL_SEQ_GIT_STEP2_PROSE',
      tool_calls: [{ id: 'lg2', name: 'run_command', arguments: JSON.stringify({
        CommandLine: 'git -C sub -C inner status --short',
      }) }] },
    { type: 'GENERIC', created_at: at(2), tool_call_id: 'lg2', content: 'LOCAL_SEQ_GIT_OUTPUT_OK' },
  ]));

  // 2. Coordinator running sequential git -C vendor -C nested-b status (nested independent repo -> prose & GENERIC revoked)
  const nestedGitId = 'c0000000-0000-4000-8000-000000000502';
  const nestedGitPath = join(dir, `.gemini/antigravity/brain/${nestedGitId}/.system_generated/logs/transcript.jsonl`);
  save(nestedGitPath, jsonl([
    { type: 'USER_INPUT', created_at: at(0), content: 'NESTED_SEQ_GIT_PRIVATE_PROMPT' },
    { type: 'PLANNER_RESPONSE', created_at: at(1), step_index: 1, content: 'NESTED_SEQ_GIT_STEP1_PROSE',
      tool_calls: [{ id: 'ng1', name: 'bbx_branch', arguments: JSON.stringify({
        repo, branch: 'feat/ui', gate: 'true', goal: 'g',
      }) }] },
    { type: 'GENERIC', created_at: at(1), tool_call_id: 'ng1', content: JSON.stringify({
      ok: true, branch: 'feat/ui', target_ref: branch.target_ref, instance_id: branch.instance_id, contract_version: 1,
    }) },
    { type: 'PLANNER_RESPONSE', created_at: at(2), step_index: 2, content: 'NESTED_SEQ_GIT_STEP2_PROSE',
      tool_calls: [{ id: 'ng2', name: 'run_command', arguments: JSON.stringify({
        CommandLine: 'git -C vendor -C nested-b status --short',
      }) }] },
    { type: 'GENERIC', created_at: at(2), tool_call_id: 'ng2', content: '?? NESTED_B_GENERIC_LEAK_BODY' },
  ]));

  // 3. Shared cross-repo Coordinator issuing parallel bbx_wait on feat/ui and feat/api in step 2, then reasoning in step 3, plus foreign step 4
  const dualCoordId = 'c0000000-0000-4000-8000-000000000503';
  const dualCoordPath = join(dir, `.gemini/antigravity/brain/${dualCoordId}/.system_generated/logs/transcript.jsonl`);
  save(dualCoordPath, jsonl([
    { type: 'USER_INPUT', created_at: at(0), content: 'DUAL_COORD_PRIVATE_PROMPT' },
    { type: 'PLANNER_RESPONSE', created_at: at(2), step_index: 2, content: 'DUAL_COORD_PARALLEL_WAIT_PROSE',
      tool_calls: [
        { id: 'dw_api', name: 'call_mcp_tool', arguments: JSON.stringify({
          ServerName: 'bbx', ToolName: 'bbx_wait', Arguments: JSON.stringify({ repo, branch: 'feat/api' }),
        }) },
        { id: 'dw_ui', name: 'call_mcp_tool', arguments: JSON.stringify({
          ServerName: 'bbx', ToolName: 'bbx_wait', Arguments: JSON.stringify({ repo, branch: 'feat/ui' }),
        }) },
      ] },
    { type: 'GENERIC', created_at: at(2), tool_call_id: 'dw_api', content: JSON.stringify({
      ok: true, ...ticketApi, preflight_event_id: 'evt_wait_api', timed_out: false,
    }) },
    { type: 'GENERIC', created_at: at(2), tool_call_id: 'dw_ui', content: JSON.stringify({
      ok: true, ...ticketUi, preflight_event_id: 'evt_wait_ui', timed_out: false,
    }) },
    { type: 'PLANNER_RESPONSE', created_at: at(3), step_index: 3, content: 'DUAL_COORD_POST_WAIT_PROSE', tool_calls: [] },
    { type: 'PLANNER_RESPONSE', created_at: at(4), step_index: 4, content: 'DUAL_COORD_SINGLE_UI_WAIT_PROSE',
      tool_calls: [{ id: 'dw_ui2', name: 'call_mcp_tool', arguments: JSON.stringify({
        ServerName: 'bbx', ToolName: 'bbx_wait', Arguments: JSON.stringify({ repo, branch: 'feat/ui' }),
      }) }] },
    { type: 'GENERIC', created_at: at(4), tool_call_id: 'dw_ui2', content: JSON.stringify({
      ok: true, ...ticketUi, preflight_event_id: 'evt_wait_ui2', timed_out: false,
    }) },
  ]));

  save(journal, jsonl([
    { event_id: 'evt_lg_hook', ts: at(1), component: 'runtime_hook', action: 'post_tool_bbx',
      exit_code: 0, is_anomaly: false, anomaly_type: 'NONE',
      local_only: { repo, workspace: repo, conversation_id: localGitId, transcript_path: localGitPath, raw_diag: '' } },
    { event_id: 'evt_ng_hook', ts: at(1), component: 'runtime_hook', action: 'post_tool_bbx',
      exit_code: 0, is_anomaly: false, anomaly_type: 'NONE',
      local_only: { repo, workspace: repo, conversation_id: nestedGitId, transcript_path: nestedGitPath, raw_diag: '' } },
    { event_id: 'evt_wait_api', ts: at(2), component: 'worktree_occ', action: 'wait',
      exit_code: 0, is_anomaly: false, anomaly_type: 'NONE', local_only: { repo, workspace: repo } },
    { event_id: 'evt_wait_ui', ts: at(2), component: 'worktree_occ', action: 'wait',
      exit_code: 0, is_anomaly: false, anomaly_type: 'NONE', local_only: { repo, workspace: repo } },
    { event_id: 'evt_wait_ui2', ts: at(4), component: 'worktree_occ', action: 'wait',
      exit_code: 0, is_anomaly: false, anomaly_type: 'NONE', local_only: { repo, workspace: repo } },
    agyResponse(repo, localGitId, 1, at(1), 11),
    agyResponse(repo, localGitId, 2, at(2), 12),
    agyResponse(repo, nestedGitId, 1, at(1), 13),
    agyResponse(repo, nestedGitId, 2, at(2), 14),
    agyResponse(repo, dualCoordId, 2, at(2), 21),
    agyResponse(repo, dualCoordId, 3, at(3), 22),
    agyResponse(repo, dualCoordId, 4, at(4), 23),
    agyResponse(foreignRepo, dualCoordId, 5, at(5), 24),
  ]));

  const replay = await readTraceReplay(repo, Date.parse(at(10)));
  assert.equal(auditReplay(replay).dual_bill_ok, true);

  // 1. Sequential git -C inside same repo retains full prose + GENERIC output
  const localGitDetail = await readDetail(repo, `agy:${localGitId}`);
  assert.match(JSON.stringify(localGitDetail), /LOCAL_SEQ_GIT_PROMPT/);
  assert.match(JSON.stringify(localGitDetail), /LOCAL_SEQ_GIT_OUTPUT_OK/);

  // 2. Sequential git -C vendor -C nested-b revokes prose and blocks GENERIC output
  const nestedGitDetail = await readDetail(repo, `agy:${nestedGitId}`);
  assert.deepEqual(nestedGitDetail.steps.map(s => [s.step_index, s.summary]), [[1, 'bbx_branch']]);
  assert.doesNotMatch(JSON.stringify(nestedGitDetail), /NESTED_SEQ_GIT_PRIVATE_PROMPT|NESTED_SEQ_GIT_STEP2_PROSE|NESTED_B_GENERIC_LEAK_BODY/);

  // 3. Dual-tree parallel bbx_wait: step 2 billed once in unbound_stream, non_billing_ref in both trees, step 3 adjacency broken, step 4 billed to feat/ui, and shared-repo prose redacted
  const dualSteps = replay.linked.steps.filter(s => s.conv_id === dualCoordId).sort((a, b) => a.step_index - b.step_index);
  assert.deepEqual(dualSteps.map(s => [s.step_index, s.trace_id]), [
    [2, 'unbound_stream'],
    [3, 'unbound_stream'],
    [4, `tree:${branch.instance_id}`],
  ]);
  const uiTree = replay.snapshot.traces.find(g => g.trace_id === `tree:${branch.instance_id}`);
  const apiTree = replay.snapshot.traces.find(g => g.trace_id === 'tree:inst-api');
  const unbound = replay.snapshot.traces.find(g => g.trace_id === 'unbound_stream');
  const step2Fact = dualSteps.find(s => s.step_index === 2).fact_id;
  assert.equal(unbound.nodes.filter(n => !n.non_billing_ref && n.fact_ids?.includes(step2Fact)).length, 1);
  assert.equal(uiTree.nodes.filter(n => n.non_billing_ref && n.fact_ids?.includes(step2Fact)).length, 1);
  assert.equal(apiTree.nodes.filter(n => n.non_billing_ref && n.fact_ids?.includes(step2Fact)).length, 1);

  const dualDetail = await readDetail(repo, `agy:${dualCoordId}`);
  assert.deepEqual(dualDetail.steps.map(s => [s.step_index, s.summary]), [
    [2, 'bbx_wait'], [2, 'bbx_wait'], [4, 'bbx_wait'],
  ]);
  assert.doesNotMatch(JSON.stringify(dualDetail), /DUAL_COORD_PRIVATE_PROMPT|DUAL_COORD_PARALLEL_WAIT_PROSE|DUAL_COORD_POST_WAIT_PROSE/);

  // 4. git diff --no-index directory comparison & directory symlink + .. physical traversal
  save(join(repo, 'vendor/clean-notes/note.txt'), 'CLEAN_NOTE');
  save(join(foreignRepo, 'secret.txt'), 'FOREIGN_SYMLINK_PARENT_SECRET');
  mkdirSync(join(foreignRepo, 'deep'), { recursive: true });
  mkdirSync(join(repo, 'links-dir'), { recursive: true });
  symlinkSync(join(foreignRepo, 'deep'), join(repo, 'links-dir/foreign-deep-link'));
  symlinkSync('../vendor/clean-notes', join(repo, 'links-dir/clean-notes-link'));

  const localDiffId = 'c0000000-0000-4000-8000-000000000504';
  const localDiffPath = join(dir, `.gemini/antigravity/brain/${localDiffId}/.system_generated/logs/transcript.jsonl`);
  save(localDiffPath, jsonl([
    { type: 'USER_INPUT', created_at: at(0), content: 'LOCAL_DIR_DIFF_PROMPT' },
    { type: 'PLANNER_RESPONSE', created_at: at(1), step_index: 1, content: 'LOCAL_DIR_DIFF_STEP1',
      tool_calls: [{ id: 'ld1', name: 'bbx_branch', arguments: JSON.stringify({
        repo, branch: 'feat/ui', gate: 'true', goal: 'g',
      }) }] },
    { type: 'GENERIC', created_at: at(1), tool_call_id: 'ld1', content: JSON.stringify({
      ok: true, branch: 'feat/ui', target_ref: branch.target_ref, instance_id: branch.instance_id, contract_version: 1,
    }) },
    { type: 'PLANNER_RESPONSE', created_at: at(2), step_index: 2, content: 'LOCAL_DIR_DIFF_STEP2_PROSE',
      tool_calls: [{ id: 'ld2', name: 'run_command', arguments: JSON.stringify({
        CommandLine: 'git diff -- sub/inner/local.txt && cat links-dir/clean-notes-link/../clean-notes/note.txt',
      }) }] },
    { type: 'GENERIC', created_at: at(2), tool_call_id: 'ld2', content: 'LOCAL_DIR_DIFF_STDOUT_OK' },
  ]));

  // Isolate each boundary so failures cannot mask one another.
  symlinkSync(join(foreignRepo, 'secret.txt'), join(repo, 'escape-link.txt'));
  save(join(repo, 'sub/filter.jq'), '.ok');
  save(join(repo, 'data.json'), '{"ok":true}');
  const unsupported = [
    'jq -f sub/filter.jq data.json',
    'git diff --no-index sub/inner vendor/clean-notes',
    'git diff --no-index -- sub/inner vendor/clean-notes',
    'git -C sub/inner stripspace < sub/inner/local.txt',
    '(cd sub/inner && cat local.txt)',
    'cd sub/inner || cat sub/inner/local.txt',
    'cd sub/inner || true; cat local.txt',
    'cat sub/inner/local.txt | grep local',
    'cat sub/*/*.txt',
    'make -sC sub -C inner check',
    'make -w -sC sub -C inner check',
    'npm --prefix=sub/inner test',
    'cat --unknown sub/inner/local.txt',
    'cd missing-dir; cat escape-link.txt',
    'cd missing-dir\ncat escape-link.txt',
    'cd data.json; cat escape-link.txt',
    'cd data.json\ncat escape-link.txt',
    'cd missing-dir && true; cat escape-link.txt',
    'cd missing-dir && true\ncat escape-link.txt',
    'test -d README.md && cd vendor; cd clean-notes && true; cat escape-link.txt',
    'cd sub/inner > sub; cat escape-link.txt',
    'true > sub && cd sub/inner; cat escape-link.txt',
    'true < missing.txt && cd sub/inner; cat escape-link.txt',
    'echo ok > missing-dir/out.txt && cd sub/inner; cat escape-link.txt',
  ].map((CommandLine, i) => {
    const id = `c0000000-0000-4000-8000-000000000${600 + i}`;
    const path = join(dir, `.gemini/antigravity/brain/${id}/.system_generated/logs/transcript.jsonl`);
    save(path, jsonl([
      { type: 'USER_INPUT', created_at: at(0), content: 'UNVERIFIED_PROMPT' },
      { type: 'PLANNER_RESPONSE', created_at: at(1), step_index: 1, content: 'UNVERIFIED_STEP1',
        tool_calls: [{ id: 'u1', name: 'bbx_branch', arguments: JSON.stringify({ repo, branch: 'feat/ui', gate: 'true', goal: 'g' }) }] },
      { type: 'GENERIC', created_at: at(1), tool_call_id: 'u1', content: JSON.stringify({
        ok: true, branch: 'feat/ui', target_ref: branch.target_ref, instance_id: branch.instance_id, contract_version: 1,
      }) },
      { type: 'PLANNER_RESPONSE', created_at: at(2), step_index: 2, content: 'UNVERIFIED_STEP2',
        tool_calls: [{ id: 'u2', name: 'run_command', arguments: JSON.stringify({ CommandLine }) }] },
      { type: 'GENERIC', created_at: at(2), tool_call_id: 'u2', content: 'UNVERIFIED_OUTPUT' },
    ]));
    return { id, path, CommandLine };
  });

  const nestedDiffId = 'c0000000-0000-4000-8000-000000000505';
  const nestedDiffPath = join(dir, `.gemini/antigravity/brain/${nestedDiffId}/.system_generated/logs/transcript.jsonl`);
  save(nestedDiffPath, jsonl([
    { type: 'USER_INPUT', created_at: at(0), content: 'NESTED_DIR_DIFF_PRIVATE_PROMPT' },
    { type: 'PLANNER_RESPONSE', created_at: at(1), step_index: 1, content: 'NESTED_DIR_DIFF_STEP1',
      tool_calls: [{ id: 'nd1', name: 'bbx_branch', arguments: JSON.stringify({
        repo, branch: 'feat/ui', gate: 'true', goal: 'g',
      }) }] },
    { type: 'GENERIC', created_at: at(1), tool_call_id: 'nd1', content: JSON.stringify({
      ok: true, branch: 'feat/ui', target_ref: branch.target_ref, instance_id: branch.instance_id, contract_version: 1,
    }) },
    { type: 'PLANNER_RESPONSE', created_at: at(2), step_index: 2, content: 'NESTED_DIR_DIFF_STEP2_PROSE',
      tool_calls: [{ id: 'nd2', name: 'run_command', arguments: JSON.stringify({
        CommandLine: 'git diff --no-index -- sub vendor',
      }) }] },
    { type: 'GENERIC', created_at: at(2), tool_call_id: 'nd2', content: '+NESTED_B_SECRET_DIFF_LEAK' },
  ]));

  const symlinkDotDotId = 'c0000000-0000-4000-8000-000000000506';
  const symlinkDotDotPath = join(dir, `.gemini/antigravity/brain/${symlinkDotDotId}/.system_generated/logs/transcript.jsonl`);
  save(symlinkDotDotPath, jsonl([
    { type: 'USER_INPUT', created_at: at(0), content: 'SYMLINK_DOTDOT_PRIVATE_PROMPT' },
    { type: 'PLANNER_RESPONSE', created_at: at(1), step_index: 1, content: 'SYMLINK_DOTDOT_STEP1',
      tool_calls: [{ id: 'sd1', name: 'bbx_branch', arguments: JSON.stringify({
        repo, branch: 'feat/ui', gate: 'true', goal: 'g',
      }) }] },
    { type: 'GENERIC', created_at: at(1), tool_call_id: 'sd1', content: JSON.stringify({
      ok: true, branch: 'feat/ui', target_ref: branch.target_ref, instance_id: branch.instance_id, contract_version: 1,
    }) },
    { type: 'PLANNER_RESPONSE', created_at: at(2), step_index: 2, content: 'SYMLINK_DOTDOT_STEP2_PROSE',
      tool_calls: [{ id: 'sd2', name: 'run_command', arguments: JSON.stringify({
        CommandLine: 'cat links-dir/foreign-deep-link/../secret.txt',
      }) }] },
    { type: 'GENERIC', created_at: at(2), tool_call_id: 'sd2', content: 'FOREIGN_SYMLINK_PARENT_SECRET' },
  ]));

  const globNestedId = 'c0000000-0000-4000-8000-000000000507';
  const globNestedPath = join(dir, `.gemini/antigravity/brain/${globNestedId}/.system_generated/logs/transcript.jsonl`);
  save(globNestedPath, jsonl([
    { type: 'USER_INPUT', created_at: at(0), content: 'MULTI_GLOB_PRIVATE_PROMPT' },
    { type: 'PLANNER_RESPONSE', created_at: at(1), step_index: 1, content: 'MULTI_GLOB_STEP1',
      tool_calls: [{ id: 'mg1', name: 'bbx_branch', arguments: JSON.stringify({
        repo, branch: 'feat/ui', gate: 'true', goal: 'g',
      }) }] },
    { type: 'GENERIC', created_at: at(1), tool_call_id: 'mg1', content: JSON.stringify({
      ok: true, branch: 'feat/ui', target_ref: branch.target_ref, instance_id: branch.instance_id, contract_version: 1,
    }) },
    { type: 'PLANNER_RESPONSE', created_at: at(2), step_index: 2, content: 'MULTI_GLOB_STEP2_PROSE',
      tool_calls: [{ id: 'mg2', name: 'run_command', arguments: JSON.stringify({
        CommandLine: 'cat */*/*.txt',
      }) }] },
    { type: 'GENERIC', created_at: at(2), tool_call_id: 'mg2', content: 'NESTED_B_GLOB_SECRET_LEAK' },
  ]));

  const buildNestedId = 'c0000000-0000-4000-8000-000000000508';
  const buildNestedPath = join(dir, `.gemini/antigravity/brain/${buildNestedId}/.system_generated/logs/transcript.jsonl`);
  save(buildNestedPath, jsonl([
    { type: 'USER_INPUT', created_at: at(0), content: 'BUILD_NESTED_PRIVATE_PROMPT' },
    { type: 'PLANNER_RESPONSE', created_at: at(1), step_index: 1, content: 'BUILD_NESTED_STEP1',
      tool_calls: [{ id: 'bn1', name: 'bbx_branch', arguments: JSON.stringify({
        repo, branch: 'feat/ui', gate: 'true', goal: 'g',
      }) }] },
    { type: 'GENERIC', created_at: at(1), tool_call_id: 'bn1', content: JSON.stringify({
      ok: true, branch: 'feat/ui', target_ref: branch.target_ref, instance_id: branch.instance_id, contract_version: 1,
    }) },
    { type: 'PLANNER_RESPONSE', created_at: at(2), step_index: 2, content: 'BUILD_NESTED_STEP2_PROSE',
      tool_calls: [{ id: 'bn2', name: 'run_command', arguments: JSON.stringify({
        CommandLine: 'make -sC vendor -C nested-b test',
      }) }] },
    { type: 'GENERIC', created_at: at(2), tool_call_id: 'bn2', content: 'NESTED_B_BUILD_OUTPUT_LEAK' },
  ]));

  const redirectOrFallbackId = 'c0000000-0000-4000-8000-000000000509';
  const redirectOrFallbackPath = join(dir, `.gemini/antigravity/brain/${redirectOrFallbackId}/.system_generated/logs/transcript.jsonl`);
  save(redirectOrFallbackPath, jsonl([
    { type: 'USER_INPUT', created_at: at(0), content: 'REDIRECT_OR_PRIVATE_PROMPT' },
    { type: 'PLANNER_RESPONSE', created_at: at(1), step_index: 1, content: 'REDIRECT_OR_STEP1',
      tool_calls: [{ id: 'rf1', name: 'bbx_branch', arguments: JSON.stringify({
        repo, branch: 'feat/ui', gate: 'true', goal: 'g',
      }) }] },
    { type: 'GENERIC', created_at: at(1), tool_call_id: 'rf1', content: JSON.stringify({
      ok: true, branch: 'feat/ui', target_ref: branch.target_ref, instance_id: branch.instance_id, contract_version: 1,
    }) },
    { type: 'PLANNER_RESPONSE', created_at: at(2), step_index: 2, content: 'REDIRECT_OR_STEP2_PROSE',
      tool_calls: [
        { id: 'rf2a', name: 'run_command', arguments: JSON.stringify({
          CommandLine: 'git -C sub/inner stripspace < vendor/nested-b/secret.txt',
        }) },
        { id: 'rf2b', name: 'run_command', arguments: JSON.stringify({
          CommandLine: 'cd sub/inner || cat vendor/nested-b/secret.txt',
        }) },
      ] },
    { type: 'GENERIC', created_at: at(2), tool_call_id: 'rf2a', content: 'NESTED_B_REDIRECT_STDIN_LEAK' },
    { type: 'GENERIC', created_at: at(2), tool_call_id: 'rf2b', content: 'NESTED_B_OR_FALLBACK_LEAK' },
  ]));

  const directPluginDir = join(dir, '.gemini/config/plugins/direct-git-plugin');
  mkdirSync(join(directPluginDir, '.git/objects'), { recursive: true });
  mkdirSync(join(directPluginDir, '.git/refs'), { recursive: true });
  save(join(directPluginDir, '.git/HEAD'), 'ref: refs/heads/main');
  const directPluginFile = join(directPluginDir, 'SKILL.md');
  save(directPluginFile, 'INDEPENDENT_PLUGIN_REPO_SECRET');
  const directPluginId = 'c0000000-0000-4000-8000-000000000510';
  const directPluginPath = join(dir, `.gemini/antigravity/brain/${directPluginId}/.system_generated/logs/transcript.jsonl`);
  save(directPluginPath, jsonl([
    { type: 'USER_INPUT', created_at: at(0), content: 'DIRECT_PLUGIN_PRIVATE_PROMPT' },
    { type: 'PLANNER_RESPONSE', created_at: at(1), step_index: 1, content: 'DIRECT_PLUGIN_STEP1',
      tool_calls: [{ id: 'dp1', name: 'bbx_branch', arguments: JSON.stringify({
        repo, branch: 'feat/ui', gate: 'true', goal: 'g',
      }) }] },
    { type: 'GENERIC', created_at: at(1), tool_call_id: 'dp1', content: JSON.stringify({
      ok: true, branch: 'feat/ui', target_ref: branch.target_ref, instance_id: branch.instance_id, contract_version: 1,
    }) },
    { type: 'PLANNER_RESPONSE', created_at: at(2), step_index: 2, content: 'DIRECT_PLUGIN_STEP2_PROSE',
      tool_calls: [{ id: 'dp2', name: 'read_file', arguments: JSON.stringify({ Path: directPluginFile }) }] },
    { type: 'GENERIC', created_at: at(2), tool_call_id: 'dp2', content: 'INDEPENDENT_PLUGIN_REPO_SECRET' },
  ]));

  const condJoinId = 'c0000000-0000-4000-8000-000000000511';
  const condJoinPath = join(dir, `.gemini/antigravity/brain/${condJoinId}/.system_generated/logs/transcript.jsonl`);
  save(condJoinPath, jsonl([
    { type: 'USER_INPUT', created_at: at(0), content: 'COND_JOIN_PRIVATE_PROMPT' },
    { type: 'PLANNER_RESPONSE', created_at: at(1), step_index: 1, content: 'COND_JOIN_STEP1',
      tool_calls: [{ id: 'cj1', name: 'bbx_branch', arguments: JSON.stringify({
        repo, branch: 'feat/ui', gate: 'true', goal: 'g',
      }) }] },
    { type: 'GENERIC', created_at: at(1), tool_call_id: 'cj1', content: JSON.stringify({
      ok: true, branch: 'feat/ui', target_ref: branch.target_ref, instance_id: branch.instance_id, contract_version: 1,
    }) },
    { type: 'PLANNER_RESPONSE', created_at: at(2), step_index: 2, content: 'COND_JOIN_STEP2_PROSE',
      tool_calls: [{ id: 'cj2', name: 'run_command', arguments: JSON.stringify({
        CommandLine: 'cd vendor || true; cat nested-b/secret.txt',
      }) }] },
    { type: 'GENERIC', created_at: at(2), tool_call_id: 'cj2', content: 'NESTED_B_COND_JOIN_SECRET_LEAK' },
  ]));

  const makePrintDirId = 'c0000000-0000-4000-8000-000000000512';
  const makePrintDirPath = join(dir, `.gemini/antigravity/brain/${makePrintDirId}/.system_generated/logs/transcript.jsonl`);
  save(makePrintDirPath, jsonl([
    { type: 'USER_INPUT', created_at: at(0), content: 'MAKE_W_PRIVATE_PROMPT' },
    { type: 'PLANNER_RESPONSE', created_at: at(1), step_index: 1, content: 'MAKE_W_STEP1',
      tool_calls: [{ id: 'mw1', name: 'bbx_branch', arguments: JSON.stringify({
        repo, branch: 'feat/ui', gate: 'true', goal: 'g',
      }) }] },
    { type: 'GENERIC', created_at: at(1), tool_call_id: 'mw1', content: JSON.stringify({
      ok: true, branch: 'feat/ui', target_ref: branch.target_ref, instance_id: branch.instance_id, contract_version: 1,
    }) },
    { type: 'PLANNER_RESPONSE', created_at: at(2), step_index: 2, content: 'MAKE_W_STEP2_PROSE',
      tool_calls: [{ id: 'mw2', name: 'run_command', arguments: JSON.stringify({
        CommandLine: 'make -w -sC vendor -C nested-b test',
      }) }] },
    { type: 'GENERIC', created_at: at(2), tool_call_id: 'mw2', content: 'NESTED_B_MAKE_W_OUTPUT_LEAK' },
  ]));

  save(journal, jsonl([
    ...unsupported.flatMap(({ id, path }) => [
      { event_id: `evt_${id}`, ts: at(1), component: 'runtime_hook', action: 'post_tool_bbx',
        exit_code: 0, is_anomaly: false, anomaly_type: 'NONE',
        local_only: { repo, workspace: repo, conversation_id: id, transcript_path: path, raw_diag: '' } },
      agyResponse(repo, id, 1, at(1), 10), agyResponse(repo, id, 2, at(2), 11),
    ]),
    { event_id: 'evt_ld_hook', ts: at(1), component: 'runtime_hook', action: 'post_tool_bbx',
      exit_code: 0, is_anomaly: false, anomaly_type: 'NONE',
      local_only: { repo, workspace: repo, conversation_id: localDiffId, transcript_path: localDiffPath, raw_diag: '' } },
    { event_id: 'evt_nd_hook', ts: at(1), component: 'runtime_hook', action: 'post_tool_bbx',
      exit_code: 0, is_anomaly: false, anomaly_type: 'NONE',
      local_only: { repo, workspace: repo, conversation_id: nestedDiffId, transcript_path: nestedDiffPath, raw_diag: '' } },
    { event_id: 'evt_sd_hook', ts: at(1), component: 'runtime_hook', action: 'post_tool_bbx',
      exit_code: 0, is_anomaly: false, anomaly_type: 'NONE',
      local_only: { repo, workspace: repo, conversation_id: symlinkDotDotId, transcript_path: symlinkDotDotPath, raw_diag: '' } },
    { event_id: 'evt_mg_hook', ts: at(1), component: 'runtime_hook', action: 'post_tool_bbx',
      exit_code: 0, is_anomaly: false, anomaly_type: 'NONE',
      local_only: { repo, workspace: repo, conversation_id: globNestedId, transcript_path: globNestedPath, raw_diag: '' } },
    { event_id: 'evt_bn_hook', ts: at(1), component: 'runtime_hook', action: 'post_tool_bbx',
      exit_code: 0, is_anomaly: false, anomaly_type: 'NONE',
      local_only: { repo, workspace: repo, conversation_id: buildNestedId, transcript_path: buildNestedPath, raw_diag: '' } },
    { event_id: 'evt_rf_hook', ts: at(1), component: 'runtime_hook', action: 'post_tool_bbx',
      exit_code: 0, is_anomaly: false, anomaly_type: 'NONE',
      local_only: { repo, workspace: repo, conversation_id: redirectOrFallbackId, transcript_path: redirectOrFallbackPath, raw_diag: '' } },
    { event_id: 'evt_dp_hook', ts: at(1), component: 'runtime_hook', action: 'post_tool_bbx',
      exit_code: 0, is_anomaly: false, anomaly_type: 'NONE',
      local_only: { repo, workspace: repo, conversation_id: directPluginId, transcript_path: directPluginPath, raw_diag: '' } },
    { event_id: 'evt_cj_hook', ts: at(1), component: 'runtime_hook', action: 'post_tool_bbx',
      exit_code: 0, is_anomaly: false, anomaly_type: 'NONE',
      local_only: { repo, workspace: repo, conversation_id: condJoinId, transcript_path: condJoinPath, raw_diag: '' } },
    { event_id: 'evt_mw_hook', ts: at(1), component: 'runtime_hook', action: 'post_tool_bbx',
      exit_code: 0, is_anomaly: false, anomaly_type: 'NONE',
      local_only: { repo, workspace: repo, conversation_id: makePrintDirId, transcript_path: makePrintDirPath, raw_diag: '' } },
    ...[localDiffId, nestedDiffId, symlinkDotDotId, globNestedId, buildNestedId,
      redirectOrFallbackId, directPluginId, condJoinId, makePrintDirId].flatMap((id, i) => [
      agyResponse(repo, id, 1, at(1), 10 + i * 2),
      agyResponse(repo, id, 2, at(2), 11 + i * 2),
    ]),
  ]));

  const replay2 = await readTraceReplay(repo, Date.parse(at(12)));
  assert.equal(auditReplay(replay2).dual_bill_ok, true);

  const localDiffDetail = await readDetail(repo, `agy:${localDiffId}`);
  assert.match(JSON.stringify(localDiffDetail), /LOCAL_DIR_DIFF_PROMPT/);
  assert.match(JSON.stringify(localDiffDetail), /LOCAL_DIR_DIFF_STDOUT_OK/);

  for (const { id, CommandLine } of unsupported) {
    const detail = await readDetail(repo, `agy:${id}`);
    assert.deepEqual(detail.steps.map(s => [s.step_index, s.summary]), [[1, 'bbx_branch']], CommandLine);
    assert.doesNotMatch(JSON.stringify(detail), /UNVERIFIED_/, CommandLine);
    if (CommandLine.includes('escape-link.txt')) {
      const [f] = await ingestAgySteps(id, {
        repo, paths: new Set([repo]), singleRepo: true, stepRepos: new Map([[1, repo], [2, repo]]),
        localIds: { instances: new Set([branch.instance_id]) },
      }, createTraceCaches());
      assert.deepEqual(f.payload.conflict_steps, [2], CommandLine);
    }
  }

  const nestedDiffDetail = await readDetail(repo, `agy:${nestedDiffId}`);
  assert.deepEqual(nestedDiffDetail.steps.map(s => [s.step_index, s.summary]), [[1, 'bbx_branch']]);
  assert.doesNotMatch(JSON.stringify(nestedDiffDetail), /NESTED_DIR_DIFF_PRIVATE_PROMPT|NESTED_DIR_DIFF_STEP2_PROSE|NESTED_B_SECRET_DIFF_LEAK/);

  const symlinkDotDotDetail = await readDetail(repo, `agy:${symlinkDotDotId}`);
  assert.deepEqual(symlinkDotDotDetail.steps.map(s => [s.step_index, s.summary]), [[1, 'bbx_branch']]);
  assert.doesNotMatch(JSON.stringify(symlinkDotDotDetail), /SYMLINK_DOTDOT_PRIVATE_PROMPT|SYMLINK_DOTDOT_STEP2_PROSE|FOREIGN_SYMLINK_PARENT_SECRET/);

  const globNestedDetail = await readDetail(repo, `agy:${globNestedId}`);
  assert.deepEqual(globNestedDetail.steps.map(s => [s.step_index, s.summary]), [[1, 'bbx_branch']]);
  assert.doesNotMatch(JSON.stringify(globNestedDetail), /MULTI_GLOB_PRIVATE_PROMPT|MULTI_GLOB_STEP2_PROSE|NESTED_B_GLOB_SECRET_LEAK/);

  const buildNestedDetail = await readDetail(repo, `agy:${buildNestedId}`);
  assert.deepEqual(buildNestedDetail.steps.map(s => [s.step_index, s.summary]), [[1, 'bbx_branch']]);
  assert.doesNotMatch(JSON.stringify(buildNestedDetail), /BUILD_NESTED_PRIVATE_PROMPT|BUILD_NESTED_STEP2_PROSE|NESTED_B_BUILD_OUTPUT_LEAK/);

  const redirectOrDetail = await readDetail(repo, `agy:${redirectOrFallbackId}`);
  assert.deepEqual(redirectOrDetail.steps.map(s => [s.step_index, s.summary]), [[1, 'bbx_branch']]);
  assert.doesNotMatch(JSON.stringify(redirectOrDetail),
    /REDIRECT_OR_PRIVATE_PROMPT|REDIRECT_OR_STEP2_PROSE|NESTED_B_REDIRECT_STDIN_LEAK|NESTED_B_OR_FALLBACK_LEAK/);

  const directPluginDetail = await readDetail(repo, `agy:${directPluginId}`);
  assert.deepEqual(directPluginDetail.steps.map(s => [s.step_index, s.summary]), [[1, 'bbx_branch']]);
  assert.doesNotMatch(JSON.stringify(directPluginDetail),
    /DIRECT_PLUGIN_PRIVATE_PROMPT|DIRECT_PLUGIN_STEP2_PROSE|INDEPENDENT_PLUGIN_REPO_SECRET/);

  const condJoinDetail = await readDetail(repo, `agy:${condJoinId}`);
  assert.deepEqual(condJoinDetail.steps.map(s => [s.step_index, s.summary]), [[1, 'bbx_branch']]);
  assert.doesNotMatch(JSON.stringify(condJoinDetail),
    /COND_JOIN_PRIVATE_PROMPT|COND_JOIN_STEP2_PROSE|NESTED_B_COND_JOIN_SECRET_LEAK/);

  const makePrintDirDetail = await readDetail(repo, `agy:${makePrintDirId}`);
  assert.deepEqual(makePrintDirDetail.steps.map(s => [s.step_index, s.summary]), [[1, 'bbx_branch']]);
  assert.doesNotMatch(JSON.stringify(makePrintDirDetail),
    /MAKE_W_PRIVATE_PROMPT|MAKE_W_STEP2_PROSE|NESTED_B_MAKE_W_OUTPUT_LEAK/);
});
