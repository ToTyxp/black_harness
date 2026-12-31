import test from 'node:test';
import assert from 'node:assert/strict';
import { appendFileSync, chmodSync, linkSync, mkdirSync, renameSync, symlinkSync, unlinkSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { fixture } from './fixture.mjs';
import { createHash } from 'node:crypto';
import { deflateSync } from 'node:zlib';
import { readAncestors } from '../vault.mjs';
import { ingestLedger } from '../ingestors.mjs';
import { readDetail } from '../reader.mjs';
import { MAX_JSONL_LINE_BYTES, ACTIVE_WINDOW_HOURS, INACTIVE_HIDE_HOURS } from '../config.mjs';
import { CanonicalFact, FlowNode, FlowEdge, DualBill, HardAlert, OrphanFact, assertTopologicalDag,
  projectPoolLive, QueryError, publicError } from '../projection.mjs';
import { ByteBudgetLru, JsonlTailCursor, decode, probePid, read, resolveRepository } from '../vault.mjs';
import { authenticate, transcriptLines } from '../lock.mjs';
import { correlateFacts } from '../correlator.mjs';
import { createTraceCaches, headerAt, indexCodexRollouts, ingestAgySteps, reviewDetail,
  sliceAgyTrajectory, sliceCodexTrajectory } from '../traces.mjs';

const jsonl = rows => rows.map(row => JSON.stringify(row)).join('\n');
const msg = (type, turn_id, fields = {}) => ({ type: 'event_msg', payload: { type, turn_id, ...fields } });
const meta = (id, spawn) => ({ type: 'session_meta', payload: { id, cwd: '/repo', cli_version: '0.179.0',
  source: spawn ? { subagent: { thread_spawn: spawn } } : 'cli' } });
const rollout = (dir, id) => join(dir, 'codex-home/sessions/2026/01/01/rollout-2026-01-01T00-00-00-' + id + '.jsonl');


test('AGY host file read/edit tools verify target paths, symlinks and relative Cwd while revoking cross-repo prose', async t => {
  const { dir, repo, save, ts } = fixture(t);
  const foreign = join(dir, 'foreign-repo');
  const at = n => new Date(Date.parse(ts) + n * 1000).toISOString();
  const convId = 'file-auth';
  const transcriptPath = join(dir, `.gemini/antigravity/brain/${convId}/.system_generated/logs/transcript.jsonl`);
  const ownPlan = join(dir, `.gemini/antigravity/brain/${convId}/implementation_plan.md`);
  const guidanceDoc = join(dir, '.gemini/config/plugins/bbx-conductor/rules/WORKFLOWS.md');
  const sharedCoordPlan = join(dir, '.gemini/antigravity/brain/coord-owner/implementation_plan.md');
  const foreignPlan = join(dir, '.gemini/antigravity/brain/coord-owner/foreign_plan.md');
  save(join(repo, 'README.md'), '# local');
  save(join(repo, 'src/app.mjs'), 'export default 1;');
  save(ownPlan, '# plan');
  save(guidanceDoc, '# workflows');
  save(sharedCoordPlan, '# frozen local plan');
  save(foreignPlan, '# foreign plan');
  save(join(foreign, 'secret.txt'), 'TOP_SECRET_B');
  symlinkSync(join(foreign, 'secret.txt'), join(repo, 'escape-link.txt'));
  symlinkSync(join(foreign, 'missing-subdir'), join(repo, 'dangling-escape'));

  const localBranchStep = {
    type: 'PLANNER_RESPONSE', step_index: 1, created_at: at(1), content: 'LOCAL_BRANCH_PROSE',
    tool_calls: [{ id: 'br1', name: 'bbx_branch', arguments: { repo, branch: 'feat/ui', gate: 'true', goal: 'g' } }],
  };
  const localBranchReceipt = {
    type: 'GENERIC', tool_call_id: 'br1', content: JSON.stringify({
      ok: true, branch: 'feat/ui', target_ref: 'refs/heads/feat/ui', instance_id: 'inst-local', contract_version: 1,
    }),
  };

  // Positive: local repo read/edit, own brain plan, read-only guidance root, frozen localReadFiles, and Cwd+relative search
  save(transcriptPath, jsonl([
    { type: 'USER_INPUT', created_at: ts, content: 'LOCAL_GOAL' },
    localBranchStep, localBranchReceipt,
    { type: 'PLANNER_RESPONSE', step_index: 2, created_at: at(2), content: 'READ_LOCAL_FILES',
      tool_calls: [
        { id: 'r1', name: 'read_file', arguments: { Path: join(repo, 'README.md') } },
        { id: 'r2', name: 'view_file', arguments: { TargetFile: ownPlan } },
        { id: 'r3', name: 'read_file', arguments: { Path: guidanceDoc } },
        { id: 'r4', name: 'read_file', arguments: { Path: sharedCoordPlan } },
        { id: 'r5', name: 'grep_search', arguments: { Cwd: repo, SearchPath: 'src' } },
        { id: 'w1', name: 'edit_file', arguments: { Path: join(repo, 'src/app.mjs') } },
      ] },
  ]));
  const okFacts = await ingestAgySteps(convId, {
    repo, singleRepo: true, stepRepos: new Map([[1, repo], [2, repo]]),
    localIds: { instances: new Set(['inst-local']) },
    localReadFiles: [sharedCoordPlan],
  }, createTraceCaches());
  assert.equal(okFacts[0].payload.single_repo, true);
  assert.equal(okFacts[0].payload.boundary_steps, undefined);
  assert.equal(okFacts[0].payload.conflict_steps, undefined);
  assert.doesNotMatch(JSON.stringify(okFacts.slice(1)), /host_reads|host_writes|README|app\.mjs/);

  // Negative: foreign read, symlink escape, dangling symlink escape, .. traversal, write to guidance root, unanchored relative path
  for (const [badCall, expectConflict] of [
    [{ name: 'read_file', arguments: { Path: join(foreign, 'secret.txt') } }, true],
    [{ name: 'view_file', arguments: { AbsolutePath: join(repo, 'escape-link.txt') } }, true],
    [{ name: 'read_file', arguments: { Path: join(repo, 'dangling-escape/secret.txt') } }, true],
    [{ name: 'read_file', arguments: { Path: `${repo}/../foreign-repo/secret.txt` } }, true],
    [{ name: 'read_file', arguments: { Path: foreignPlan } }, true],
    [{ name: 'grep_search', arguments: { Cwd: repo, SearchPath: '../foreign-repo' } }, true],
    [{ name: 'write_file', arguments: { Path: guidanceDoc } }, true],
    [{ name: 'read_file', arguments: { Path: 'src/app.mjs' } }, false],
  ]) {
    save(transcriptPath, jsonl([
      { type: 'USER_INPUT', created_at: ts, content: 'LOCAL_GOAL' },
      localBranchStep, localBranchReceipt,
      { type: 'PLANNER_RESPONSE', step_index: 2, created_at: at(2), content: 'FOREIGN_FILE_PROSE',
        tool_calls: [{ id: 'bad2', ...badCall }] },
    ]));
    const rejectedFacts = await ingestAgySteps(convId, {
      repo, singleRepo: true, stepRepos: new Map([[1, repo], [2, repo]]),
      localIds: { instances: new Set(['inst-local']) },
      localReadFiles: [sharedCoordPlan],
    }, createTraceCaches());
    assert.equal(rejectedFacts[0].payload.single_repo, false, JSON.stringify(badCall));
    assert.deepEqual(rejectedFacts[0].payload.boundary_steps, [2]);
    assert.deepEqual(rejectedFacts[0].payload.conflict_steps, expectConflict ? [2] : undefined);
  }
});

test('repository named bbx distinguishes git -C path arguments from wrapped or unverified BBX CLI executables', async t => {
  const { dir, save, ts } = fixture(t);
  const bbxRepo = join(dir, 'bbx');
  const otherRepo = join(dir, 'other');
  mkdirSync(bbxRepo, { recursive: true });
  mkdirSync(otherRepo, { recursive: true });
  const at = n => new Date(Date.parse(ts) + n * 1000).toISOString();
  const convId = 'bbx-named-repo';
  const transcriptPath = join(dir, `.gemini/antigravity/brain/${convId}/.system_generated/logs/transcript.jsonl`);
  const branchStep = targetRepo => ({
    type: 'PLANNER_RESPONSE', step_index: 1, created_at: at(1), content: 'OPEN_BRANCH',
    tool_calls: [{ id: 'br1', name: 'bbx_branch', arguments: { repo: targetRepo, branch: 'feat/ui', gate: 'true', goal: 'g' } }],
  });
  const branchReceipt = {
    type: 'GENERIC', tool_call_id: 'br1', content: JSON.stringify({
      ok: true, branch: 'feat/ui', target_ref: 'refs/heads/feat/ui', instance_id: 'inst-bbx', contract_version: 1,
    }),
  };

  // A repository named bbx is a Git path operand, not a BBX executable.
  save(transcriptPath, jsonl([
    { type: 'USER_INPUT', created_at: ts, content: 'CHECK_BBX_REPO' },
    branchStep(bbxRepo), branchReceipt,
    { type: 'PLANNER_RESPONSE', step_index: 2, created_at: at(2), content: 'GIT_STATUS_LOCAL',
      tool_calls: [{ id: 'g2', name: 'run_command', arguments: {
        CommandLine: `git -C "${bbxRepo}" status --short && git --no-pager -C "${bbxRepo}" rev-parse HEAD`,
      } }] },
  ]));
  const localBbx = await ingestAgySteps(convId, {
    repo: bbxRepo, singleRepo: true, stepRepos: new Map([[1, bbxRepo], [2, bbxRepo]]),
    localIds: { instances: new Set(['inst-bbx']) },
  }, createTraceCaches());
  assert.equal(localBbx[0].payload.single_repo, true);
  assert.equal(localBbx[0].payload.boundary_steps, undefined);
  assert.equal(localBbx[0].payload.conflict_steps, undefined);

  // 2. Foreign git -C /.../bbx from otherRepo (and git -C /.../other from bbxRepo) records conflict_steps & revokes prose
  save(transcriptPath, jsonl([
    { type: 'USER_INPUT', created_at: ts, content: 'CHECK_OTHER_REPO' },
    branchStep(otherRepo), branchReceipt,
    { type: 'PLANNER_RESPONSE', step_index: 2, created_at: at(2), content: 'FOREIGN_BBX_GIT_C',
      tool_calls: [{ id: 'g2', name: 'run_command', arguments: { CommandLine: `git -C "${bbxRepo}" status` } }] },
  ]));
  const foreignGitC = await ingestAgySteps(convId, {
    repo: otherRepo, singleRepo: true, stepRepos: new Map([[1, otherRepo], [2, otherRepo]]),
    localIds: { instances: new Set(['inst-bbx']) },
  }, createTraceCaches());
  assert.equal(foreignGitC[0].payload.single_repo, false);
  assert.deepEqual(foreignGitC[0].payload.boundary_steps, [2]);
  assert.deepEqual(foreignGitC[0].payload.conflict_steps, [2]);

  // Wrappers remain unverified even when all visible paths are local.
  for (const cmd of [
    `env GIT_OPTIONAL_LOCKS=0 git -C "${bbxRepo}" rev-parse HEAD`,
    `env FOO=1 bbx status "${bbxRepo}"`, `sh -c 'bbx status ${bbxRepo}'`,
  ]) {
    save(transcriptPath, jsonl([
      { type: 'USER_INPUT', created_at: ts, content: 'WRAPPED_BBX' },
      branchStep(bbxRepo), branchReceipt,
      { type: 'PLANNER_RESPONSE', step_index: 2, created_at: at(2), content: 'WRAPPED_CALL',
        tool_calls: [{ id: 'w2', name: 'run_command', arguments: { CommandLine: cmd } }] },
    ]));
    const wrapped = await ingestAgySteps(convId, {
      repo: bbxRepo, singleRepo: true, stepRepos: new Map([[1, bbxRepo], [2, bbxRepo]]),
      localIds: { instances: new Set(['inst-bbx']) },
    }, createTraceCaches());
    assert.equal(wrapped[0].payload.single_repo, false, cmd);
    assert.deepEqual(wrapped[0].payload.boundary_steps, [2]);
  }
});

test('AGY shell file operands, relative cd, nested independent git repos and published release symlinks enforce exact ownership', async t => {
  const { dir, repo, save, ts } = fixture(t);
  const foreign = join(dir, 'foreign-repo');
  const at = n => new Date(Date.parse(ts) + n * 1000).toISOString();
  const convId = 'shell-and-nested';
  const transcriptPath = join(dir, `.gemini/antigravity/brain/${convId}/.system_generated/logs/transcript.jsonl`);

  // 1. Ordinary subdirectory inside repo
  save(join(repo, 'README.md'), '# local readme');
  save(join(repo, 'packages/sub/index.mjs'), 'export const x = 1;');
  save(join(repo, 'packages/sub dir/local.json'), '{"ok":true}');
  for (let i = 0; i < 20; i++) save(join(repo, `chain/d${i}/f.txt`), 'ok');

  // 2. Same-repo registered Git worktree nested inside repo
  const sameRepoWt = join(repo, 'worktrees-nested/child');
  const wtAdmin = join(repo, '.git/worktrees/child');
  mkdirSync(sameRepoWt, { recursive: true });
  mkdirSync(wtAdmin, { recursive: true });
  save(join(wtAdmin, 'commondir'), '../..');
  save(join(wtAdmin, 'gitdir'), join(sameRepoWt, '.git'));
  save(join(sameRepoWt, '.git'), `gitdir: ${wtAdmin}`);
  save(join(sameRepoWt, 'child-file.mjs'), 'export const child = true;');

  // 3. Independent nested Git repository A/vendor/B with its own .git alongside an ordinary sibling vendor/clean-lib
  save(join(repo, 'vendor/clean-lib/helper.mjs'), 'export const helper = 2;');
  const nestedForeign = join(repo, 'vendor/subrepo');
  mkdirSync(join(nestedForeign, '.git/objects'), { recursive: true });
  mkdirSync(join(nestedForeign, '.git/refs'), { recursive: true });
  save(join(nestedForeign, '.git/HEAD'), 'ref: refs/heads/main');
  save(join(nestedForeign, 'nested-secret.txt'), 'NESTED_SUBREPO_SECRET');
  const spacedNested = join(repo, 'vendor/sub repo');
  mkdirSync(join(spacedNested, '.git/objects'), { recursive: true });
  mkdirSync(join(spacedNested, '.git/refs'), { recursive: true });
  save(join(spacedNested, '.git/HEAD'), 'ref: refs/heads/main');
  save(join(spacedNested, 'secret.json'), '{"secret":"SPACED"}');
  const oversizedDir = join(repo, 'oversized-tree');
  for (let idx = 0; idx < 265; idx++) save(join(oversizedDir, `f-${idx}.txt`), 'line');

  // 4. Sibling foreign repo + symlinks inside repo (both direct file symlink and directory symlinks combined with ..)
  save(join(repo, 'filter.jq'), '.ok');
  save(join(repo, 'data.json'), '{"ok":true}');
  save(join(foreign, 'secret.txt'), 'FOREIGN_SIBLING_SECRET');
  save(join(foreign, 'secret.json'), '{"secret":"FOREIGN_JSON_SECRET"}');
  mkdirSync(join(foreign, 'nested-dir'), { recursive: true });
  mkdirSync(join(repo, 'links-box'), { recursive: true });
  symlinkSync(join(foreign, 'secret.txt'), join(repo, 'escape-link.txt'));
  symlinkSync(join(foreign, 'nested-dir'), join(repo, 'links-box/foreign-dir-link'));
  symlinkSync('../vendor/clean-lib', join(repo, 'links-box/clean-link'));

  // 5. Published release symlink layout (scripts/publish-release.sh:417-424) + retired snapshot + rogue external symlink
  const activeSha = 'a'.repeat(40);
  const retiredSha = 'b'.repeat(40);
  const releasesDir = join(dir, '.gemini-codex-runs/releases');
  const activeWorkflows = join(releasesDir, activeSha, 'bbx-conductor/rules/WORKFLOWS.md');
  const retiredWorkflows = join(releasesDir, retiredSha, 'bbx-conductor/rules/WORKFLOWS.md');
  save(activeWorkflows, '# Active Release Workflows');
  save(retiredWorkflows, '# Retired Release Workflows');
  symlinkSync(join(releasesDir, activeSha), join(releasesDir, 'current'));
  mkdirSync(join(dir, '.gemini/config/plugins'), { recursive: true });
  symlinkSync(join(releasesDir, 'current/bbx-conductor'), join(dir, '.gemini/config/plugins/bbx-conductor'));
  symlinkSync(foreign, join(dir, '.gemini/config/plugins/evil-plugin'));
  const directGitPluginDir = join(dir, '.gemini/config/plugins/git-checkout-plugin');
  mkdirSync(join(directGitPluginDir, '.git/objects'), { recursive: true });
  mkdirSync(join(directGitPluginDir, '.git/refs'), { recursive: true });
  save(join(directGitPluginDir, '.git/HEAD'), 'ref: refs/heads/main');
  const directGitPluginSkill = join(directGitPluginDir, 'skills/SKILL.md');
  save(directGitPluginSkill, '# Independent Git Checkout Plugin');
  const pluginWorkflowsLink = join(dir, '.gemini/config/plugins/bbx-conductor/rules/WORKFLOWS.md');
  const roguePluginLink = join(dir, '.gemini/config/plugins/evil-plugin/secret.txt');

  const localBranchStep = {
    type: 'PLANNER_RESPONSE', step_index: 1, created_at: at(1), content: 'OPEN_LOCAL',
    tool_calls: [{ id: 'br1', name: 'bbx_branch', arguments: { repo, branch: 'feat/ui', gate: 'true', goal: 'g' } }],
  };
  const localBranchReceipt = {
    type: 'GENERIC', tool_call_id: 'br1', content: JSON.stringify({
      ok: true, branch: 'feat/ui', target_ref: 'refs/heads/feat/ui', instance_id: 'inst-local', contract_version: 1,
    }),
  };

  // Positive: local shell reads (including line-number options cat -n, grep -n, rg -n), relative cd, ordinary subdir, same-repo registered worktree, and published release symlink
  save(transcriptPath, jsonl([
    { type: 'USER_INPUT', created_at: ts, content: 'LOCAL_INSPECTION' },
    localBranchStep, localBranchReceipt,
    { type: 'PLANNER_RESPONSE', step_index: 2, created_at: at(2), content: 'LOCAL_CHECKS',
      tool_calls: [
        { id: 'c1', name: 'run_command', arguments: {
          CommandLine: [
            'cd packages/sub && cat -n index.mjs && cd ../..',
            'head -n 5 README.md && tail -c12 README.md && wc -lw README.md',
            'grep -rn export packages/sub && grep -n -e local README.md',
            'rg -n export vendor/clean-lib && rg -n export worktrees-nested',
            'rg --line-number -C 2 export packages/sub/index.mjs && rg --files packages/sub',
            'ls -la packages && ls -R packages/sub && cat packages/sub/*.mjs',
            'test -f README.md && [ -d packages ] && echo EXISTS',
            'cat < README.md > /dev/null',
            'rg local < README.md',
            'cd chain/d0 && ' + Array.from({ length: 19 }, (_, i) => `cd ../d${i + 1}`).join(' && ') + ' && cat f.txt && cd ../..',
          ].join(' && '),
        } },
        { id: 'c2', name: 'run_command', arguments: {
          CommandLine: [
            `git -C "${sameRepoWt}" status --short`,
            'git -C packages -C sub status --short',
            'git -C worktrees-nested -C child status --short',
            'git -C packages/sub -C ../../vendor/clean-lib status --short',
            'git -P diff --stat -- packages/sub/index.mjs',
            'cat links-box/clean-link/../clean-lib/helper.mjs',
            `cat -nb "${pluginWorkflowsLink}"`,
          ].join(' && '),
        } },
        { id: 'c3', name: 'run_command', arguments: {
          CommandLine: 'true; pwd\nfalse; echo local >> /dev/null',
        } },
        { id: 'r0', name: 'grep_search', arguments: { Cwd: repo, SearchPath: 'vendor/clean-lib', Query: 'helper' } },
        { id: 'f0', name: 'find_by_name', arguments: { Cwd: repo, SearchDirectory: 'packages/sub' } },
        { id: 'r1', name: 'read_file', arguments: { Path: join(repo, 'packages/sub/index.mjs') } },
        { id: 'r2', name: 'read_file', arguments: { Path: join(sameRepoWt, 'child-file.mjs') } },
        { id: 'r3', name: 'read_file', arguments: { Path: pluginWorkflowsLink } },
      ] },
  ]));
  const okFacts = await ingestAgySteps(convId, {
    repo, paths: new Set([repo, sameRepoWt]), singleRepo: true,
    stepRepos: new Map([[1, repo], [2, repo]]),
    localIds: { instances: new Set(['inst-local']) },
  }, createTraceCaches());
  assert.equal(okFacts[0].payload.single_repo, true);
  assert.equal(okFacts[0].payload.boundary_steps, undefined);
  assert.equal(okFacts[0].payload.conflict_steps, undefined);
  assert.doesNotMatch(JSON.stringify(okFacts.slice(1)), /host_shells|WORKFLOWS|child-file/);

  // Each unsupported command must revoke prose on its own, even with local operands.
  // Complex syntax and unsupported tools do not establish a precise execution cwd
  // or recursive traversal. Only explicit path evidence requires a conflict below.
  const unverifiedCommands = [
    'jq -rf filter.jq data.json', 'sed -n -e "1p" README.md',
    'awk "1" README.md', 'find packages/sub -type f', 'python3 -c "print(1)"',
    'make -sC packages -C sub test', 'make -w -sC packages -C sub test',
    'make -j2 -sCpackages/sub test', 'make --eval="all:" test',
    'npm --prefix=packages/sub test', 'npm --prefix packages/sub test',
    'pnpm test', 'yarn --cwd packages/sub test', 'cargo test',
    'rm README.md', 'cp README.md copy.md', 'mv README.md copy.md',
    'git diff --no-index packages/sub vendor/clean-lib',
    'git diff --no-index -- packages/sub vendor/clean-lib',
    'git diff --ext-diff README.md', 'git show --textconv README.md',
    'git -C packages/sub stripspace < packages/sub/index.mjs',
    'git status --unknown', 'git branch new-branch',
    '(cd packages/sub && cat index.mjs)', '(cd packages/sub || cat README.md)',
    '(cd packages/sub || true; cat README.md)',
    'cat README.md | wc -l', 'false || cat README.md',
    'cat packages/*/*.mjs', 'cat packages/**', 'cat packages/**/index.mjs',
    'cat --unknown-arity-flag README.md', 'head -n many README.md',
    'grep --unknown local README.md', 'rg --unknown export packages/sub',
    'cd', 'cd - && cat secret.txt', 'cd -Z packages',
    'FOO=local cat README.md', 'env cat README.md', 'nohup cat README.md',
    'exec cat README.md', 'time cat README.md', 'command cat README.md',
    'cat "$FILE"', 'cat $(echo README.md)', 'cat `echo README.md`',
    'cat <<EOF\nlocal\nEOF', 'cat README.md 2>&1', 'cat README.md > "$OUT"',
    'git -C "$UNKNOWN_DIR" -C packages/sub status',
    'make -C "$UNKNOWN_DIR" -C packages/sub test',
    "grep -n 'escape-link.txt' README.md | wc -l",
    "grep -n 'escape-link.txt' packages/sub/*.mjs",
    'cat README.md | rg local',
    'curl https://example.com',
    'curl --url=https://example.com/a/b',
    "grep -n 'escape-link.txt' packages/*/*.mjs",
    "rg local <<< 'local'",
    'rg local <<EOF\nlocal\nEOF',
    'cd vendor || cat subrepo/nested-secret.txt',
    "python3 <<< 'local'",
    'cd vendor | cat subrepo/nested-secret.txt',
    '(cd vendor); cat subrepo/nested-secret.txt',
    "/usr/bin/python3 -c 'print(1)'",
    "cat <<'EOF'\nrg local\nEOF",
    'grep -fdata.json README.md',
    'rg -fdata.json README.md',
    "env /usr/bin/python3 -c 'print(1)'",
    "python3 -c 'print(1 / 2)'",
    'jq . "packages/sub dir/local.json"',
    'cd missing-a && true; cd missing-b && true; cd missing-c && true; cd missing-d && true; cd missing-e && true; cd missing-f && true; cd missing-g && true; cd missing-h && true; cd missing-i && true; cat README.md',
    'npm --prefix="vendor/sub repo" test',
    '/usr/bin/env jq . "vendor/sub repo/secret.json"',
    'git diff --no-index packages vendor', 'git diff --no-index -- packages vendor',
    'git diff packages vendor --no-index', 'git grep --no-index SECRET -- vendor',
    'git diff --no-index packages oversized-tree', 'find vendor -type f',
    'cat vendor/*/*.txt', 'cat */*/*.txt', 'head -n 5 oversized-tree/*/*.txt',
    'make -C vendor -C subrepo test', 'make -sC vendor -C subrepo test',
    'make -w -sC vendor -C subrepo test', 'make -wsC vendor -C subrepo test',
    'make -sCvendor -Csubrepo test', 'make --directory=vendor --directory=subrepo -f Makefile',
    'make -C vendor -f subrepo/Makefile',
    "grep -n 'escape-link.txt' ../foreign-repo/secret.txt packages/sub/*.mjs",
    'cat README.md 2>escape-link.txt',
    `curl file://${join(foreign, 'secret.txt')}`,
    'grep -f../foreign-repo/secret.txt README.md',
    'rg -f../foreign-repo/secret.txt README.md',
    "grep -n 'escape-link.txt' ../foreign-repo/secret.txt packages/*/*.mjs",
    'grep -fvendor/subrepo/nested-secret.txt README.md',
    'rg -fvendor/subrepo/nested-secret.txt README.md',
    "python3 <<< \"open('../foreign-repo/secret.txt')\"",
    '/usr/bin/python3 ../foreign-repo/secret.txt',
    "cat <<'EOF'\nopen('../foreign-repo/secret.txt')\nEOF",
    'grep -fescape-link.txt README.md',
    'rg -fescape-link.txt README.md',
    'env /usr/bin/python3 ../foreign-repo/secret.txt',
    'jq . "vendor/sub repo/secret.json"',
    'cd packages/sub && false || cat vendor/subrepo/nested-secret.txt',
    'cd vendor && npm --prefix=subrepo test', 'cd vendor && yarn --cwd=subrepo test',
    'cd packages/sub > packages && cat index.mjs',
    'true > packages && cd packages/sub && cat index.mjs',
    'git -C missing-dir/../packages/sub status',
    'cd -P missing-dir/../packages/sub && cat index.mjs',
    'cd packages/sub < README.md/ && cat index.mjs',
  ];
  const conflictingCommands = [
    'git ls-files --others -- vendor', 'git ls-files -o',
    "grep -n 'local' escape-link.txt | wc -l",
    'rg local',
    'grep -R SECRET < README.md',
    'cd vendor | cat ../foreign-repo/secret.txt',
    'cd vendor || cat ../foreign-repo/secret.txt',
    'cd packages/sub || cat vendor/subrepo/nested-secret.txt',
    'cd packages/sub || true; cat ../foreign-repo/secret.txt',
    '(cd vendor); cat ../foreign-repo/secret.txt',
    'cd missing-a && true; cd missing-b && true; cd missing-c && true; cd missing-d && true; cd missing-e && true; cd missing-f && true; cd missing-g && true; cd missing-h && true; cd missing-i && true; cat escape-link.txt',
    'cd vendor || true; cat subrepo/nested-secret.txt',
    'cd vendor || true && cat subrepo/nested-secret.txt',
    'false && cd packages/sub; cat escape-link.txt',
    'cd data.json; cat escape-link.txt',
    'test -d README.md && cd vendor; cd clean-lib && true; cat escape-link.txt',
    'cd packages/sub > packages; cat escape-link.txt',
    'true > packages && cd packages/sub; cat escape-link.txt',
    'true < missing.txt && cd packages/sub; cat escape-link.txt',
    'echo ok > missing-dir/out.txt && cd packages/sub; cat escape-link.txt',
    'echo ok > packages && cd packages/sub; cat escape-link.txt',
    'pwd < missing.txt && cd packages/sub; cat escape-link.txt',
    'cd packages/sub < README.md/; cat escape-link.txt',
    'cd packages/sub > missing-dir/../README.md; cat escape-link.txt',
    'cd -P missing-dir/../packages/sub; cat escape-link.txt',
    'cd -L missing-dir/../packages/sub; cat escape-link.txt',
  ];
  for (const [badCall, expectConflict] of [
    ...unverifiedCommands.map(CommandLine => [{ name: 'run_command', arguments: { CommandLine } }, false]),
    ...conflictingCommands.map(CommandLine => [{ name: 'run_command', arguments: { CommandLine } }, true]),
    // The second -C resolves from packages/sub even when Git syntax is unverified.
    [{ name: 'run_command', arguments: { CommandLine: 'git -C packages/sub -C ../.. status | wc -l' } }, false],
    [{ name: 'run_command', arguments: { CommandLine: 'git -C packages/sub -C ../.. status --unknown' } }, false],
    [{ name: 'run_command', arguments: { CommandLine: `cat "${join(foreign, 'secret.txt')}"` } }, true],
    [{ name: 'run_command', arguments: { CommandLine: `cat -n "${join(foreign, 'secret.txt')}"` } }, true],
    [{ name: 'run_command', arguments: { CommandLine: 'cat -nb ../foreign-repo/secret.txt' } }, true],
    [{ name: 'run_command', arguments: { CommandLine: `grep -n SECRET "${join(foreign, 'secret.txt')}"` } }, true],
    [{ name: 'run_command', arguments: { CommandLine: 'grep -rn SECRET ../foreign-repo' } }, true],
    [{ name: 'run_command', arguments: { CommandLine: `rg -n SECRET "${join(foreign, 'secret.txt')}"` } }, true],
    [{ name: 'run_command', arguments: { CommandLine: `rg --line-number -C 2 SECRET "${join(foreign, 'secret.txt')}"` } }, true],
    [{ name: 'run_command', arguments: { CommandLine: `rg --files "${foreign}"` } }, true],
    [{ name: 'run_command', arguments: { CommandLine: `jq -f filter.jq "${join(foreign, 'secret.json')}"` } }, false],
    [{ name: 'run_command', arguments: { CommandLine: 'jq --from-file filter.jq ../foreign-repo/secret.json' } }, false],
    [{ name: 'run_command', arguments: { CommandLine: `jq -rf filter.jq "${join(foreign, 'secret.json')}"` } }, false],
    [{ name: 'run_command', arguments: { CommandLine: 'jq --from-file=filter.jq ../foreign-repo/secret.json' } }, false],
    [{ name: 'run_command', arguments: { CommandLine: `sed -f filter.jq "${join(foreign, 'secret.txt')}"` } }, false],
    [{ name: 'run_command', arguments: { CommandLine: `awk -f filter.jq "${join(foreign, 'secret.txt')}"` } }, false],
    [{ name: 'run_command', arguments: { CommandLine: 'wc -l ../foreign-repo/secret.txt' } }, true],
    [{ name: 'run_command', arguments: { CommandLine: 'test -f escape-link.txt' } }, true],
    [{ name: 'run_command', arguments: { CommandLine: 'echo local > ../foreign-repo/secret.txt' } }, true],
    [{ name: 'run_command', arguments: { CommandLine: 'cat ../foreign-repo/secret.txt' } }, true],
    [{ name: 'run_command', arguments: { CommandLine: 'cd ../foreign-repo && cat secret.txt' } }, true],
    [{ name: 'run_command', arguments: { CommandLine: `cat < "${join(foreign, 'secret.txt')}"` } }, true],
    [{ name: 'run_command', arguments: { CommandLine: 'cat escape-link.txt' } }, true],
    // A failed cd leaves the next independent command in the original directory.
    [{ name: 'run_command', arguments: { CommandLine: 'cd missing-dir; cat escape-link.txt' } }, true],
    [{ name: 'run_command', arguments: { CommandLine: 'cd missing-dir\ncat escape-link.txt' } }, true],
    [{ name: 'run_command', arguments: { CommandLine: `python3 -c "print(open('${join(foreign, 'secret.txt')}').read())"` } }, false],
    [{ name: 'run_command', arguments: { CommandLine: 'git diff -- vendor/subrepo/nested-secret.txt' } }, true],
    [{ name: 'read_file', arguments: { Path: join(nestedForeign, 'nested-secret.txt') } }, true],
    [{ name: 'run_command', arguments: { CommandLine: `git -C "${nestedForeign}" status` } }, true],
    [{ name: 'run_command', arguments: { CommandLine: 'git -C vendor -C subrepo status' } }, true],
    [{ name: 'run_command', arguments: { CommandLine: 'git -C vendor -C subrepo -C missing-leaf status' } }, true],
    [{ name: 'run_command', arguments: { CommandLine: 'git -C packages/sub -C ../../vendor/subrepo status' } }, true],
    [{ name: 'run_command', arguments: { CommandLine: 'ls -R vendor' } }, true],
    [{ name: 'run_command', arguments: { CommandLine: 'npm --prefix=vendor/subrepo test' } }, false],
    [{ name: 'run_command', arguments: { CommandLine: 'yarn --cwd vendor/subrepo test' } }, false],
    [{ name: 'run_command', arguments: { CommandLine: 'npm -w vendor/subrepo test' } }, false],
    [{ name: 'run_command', arguments: { CommandLine: 'git -C packages/sub stripspace < vendor/subrepo/nested-secret.txt' } }, true],
    [{ name: 'run_command', arguments: { CommandLine: 'make -C packages/sub test < vendor/subrepo/nested-secret.txt' } }, true],
    [{ name: 'read_file', arguments: { Path: directGitPluginSkill } }, true],
    [{ name: 'run_command', arguments: { CommandLine: 'cat links-box/foreign-dir-link/../secret.txt' } }, true],
    [{ name: 'run_command', arguments: { CommandLine: 'cat links-box/clean-link/../subrepo/nested-secret.txt' } }, true],
    [{ name: 'run_command', arguments: { CommandLine: 'cd links-box/clean-link && cat ../subrepo/nested-secret.txt' } }, true],
    [{ name: 'run_command', arguments: { CommandLine: 'git -C links-box/foreign-dir-link/.. status' } }, true],
    [{ name: 'read_file', arguments: { Path: `${repo}/links-box/foreign-dir-link/../secret.txt` } }, true],
    [{ name: 'grep_search', arguments: { Cwd: repo, SearchPath: 'links-box/foreign-dir-link/..', Query: 'SECRET' } }, true],
    [{ name: 'run_command', arguments: { CommandLine: 'cat vendor/subrepo/nested-secret.txt' } }, true],
    [{ name: 'run_command', arguments: { CommandLine: 'rg SECRET vendor' } }, true],
    [{ name: 'run_command', arguments: { CommandLine: 'grep -rn SECRET vendor' } }, true],
    [{ name: 'run_command', arguments: { CommandLine: 'rg --files vendor' } }, true],
    [{ name: 'run_command', arguments: { CommandLine: 'find vendor/subrepo -type f' } }, false],
    [{ name: 'run_command', arguments: { CommandLine: 'rg SECRET' } }, true],
    [{ name: 'grep_search', arguments: { Cwd: repo, SearchPath: 'vendor', Query: 'SECRET' } }, true],
    [{ name: 'find_by_name', arguments: { Cwd: repo, SearchDirectory: 'vendor' } }, true],
    [{ name: 'run_command', arguments: { CommandLine: 'rg line oversized-tree' } }, false],
    [{ name: 'read_file', arguments: { Path: retiredWorkflows } }, true],
    [{ name: 'read_file', arguments: { Path: roguePluginLink } }, true],
  ]) {
    save(transcriptPath, jsonl([
      { type: 'USER_INPUT', created_at: ts, content: 'LOCAL_INSPECTION' },
      localBranchStep, localBranchReceipt,
      { type: 'PLANNER_RESPONSE', step_index: 2, created_at: at(2), content: 'BAD_STEP_PROSE',
        tool_calls: [{ id: 'bad2', ...badCall }] },
    ]));
    const badFacts = await ingestAgySteps(convId, {
      repo, paths: new Set([repo, sameRepoWt]), singleRepo: true,
      stepRepos: new Map([[1, repo], [2, repo]]),
      localIds: { instances: new Set(['inst-local']) },
    }, createTraceCaches());
    assert.equal(badFacts[0].payload.single_repo, false, JSON.stringify(badCall));
    assert.deepEqual(badFacts[0].payload.boundary_steps, [2], JSON.stringify(badCall));
    if (expectConflict !== undefined) {
      assert.deepEqual(badFacts[0].payload.conflict_steps, expectConflict ? [2] : undefined, JSON.stringify(badCall));
    }
  }
});

test('readAncestors halts diverged stop walks at the fork base without traversing pre-fork root history', async t => {
  const { repo } = fixture(t);
  const common = join(repo, '.git');
  const writeCommit = (label, parents = []) => {
    const body = `tree ${'0'.repeat(40)}\n` + parents.map(p => `parent ${p}\n`).join('') + `\n${label}\n`;
    const header = `commit ${Buffer.byteLength(body)}\0`;
    const full = Buffer.concat([Buffer.from(header), Buffer.from(body)]);
    const oid = createHash('sha1').update(full).digest('hex');
    const dir = join(common, 'objects', oid.slice(0, 2));
    mkdirSync(dir, { recursive: true });
    writeFileSync(join(dir, oid.slice(2)), deflateSync(full));
    return oid;
  };
  // Build 40 pre-fork commits H0 -> ... -> H39 -> forkBase
  let prev = null;
  for (let i = 0; i < 40; i++) prev = writeCommit(`hist-${i}`, prev ? [prev] : []);
  const forkBase = writeCommit('fork-base', [prev]);
  // Main advances 2 commits past forkBase: forkBase -> M1 -> M2
  const m1 = writeCommit('main-1', [forkBase]);
  const m2 = writeCommit('main-2', [m1]);
  // Feature branch commits forkBase -> C1 -> C2, while C3 is a later unreachable artifact
  const c1 = writeCommit('feat-1', [forkBase]);
  const c2 = writeCommit('feat-2', [c1]);
  const c3 = writeCommit('feat-3-later', [c2]);

  const cache = new Map();
  const res = await readAncestors(common, [{ tip: c2, wanted: new Set([c1, c3]), stops: new Set([m2]) }], undefined, cache);
  assert.deepEqual(res.get(c2), new Set([c1]));
  // Interleaved stop overtake stops near forkBase rather than opening all 40 pre-fork commits
  assert.ok(cache.size <= 10, `expected bounded traversal <= 10 commits, got ${cache.size}`);
});

test('same-step dual-tree verified BBX calls preserve metadata and refs while redacting shared-repo prose', async t => {
  const { dir, save, repo, ts } = fixture(t), caches = createTraceCaches();
  const at = n => new Date(Date.parse(ts) + n * 1000).toISOString();
  const convId = 'dual-tree-step';
  const path = join(dir, `.gemini/antigravity/brain/${convId}/.system_generated/logs/transcript.jsonl`);
  const call = (id, tool) => ({ id, name: 'call_mcp_tool', arguments: {
    ServerName: '"bbx"', ToolName: JSON.stringify(tool), Arguments: JSON.stringify({ repo }) } });
  const ticketA = { instance_id: 'inst-a', run_id: 'run-a', slice_id: 'sa', lease_id: 'la', generation: 1 };
  const ticketB = { instance_id: 'inst-b', run_id: 'run-b', slice_id: 'sb', lease_id: 'lb', generation: 1 };
  save(path, jsonl([
    { type: 'USER_INPUT', created_at: ts, content: 'SHARED_COORD_USER_SECRET' },
    { type: 'PLANNER_RESPONSE', step_index: 1, created_at: at(1), content: 'DUAL_WAIT_PRIVATE_PROSE',
      tool_calls: [call('wa', 'bbx_wait'), call('wb', 'bbx_wait')] },
    { type: 'GENERIC', tool_call_id: 'wa', content: JSON.stringify({ ok: true, ...ticketA, preflight_event_id: 'wait-a', timed_out: false }) },
    { type: 'GENERIC', tool_call_id: 'wb', content: JSON.stringify({ ok: true, ...ticketB, preflight_event_id: 'wait-b', timed_out: false }) },
  ]));
  const localIds = {
    instances: new Set(['inst-a', 'inst-b']),
    runs: new Set(['run-a', 'run-b']),
    leases: new Set(['la', 'lb']),
    traceByInstance: new Map([['inst-a', 'tree:inst-a'], ['inst-b', 'tree:inst-b']]),
    traceByRun: new Map([['run-a', 'tree:inst-a'], ['run-b', 'tree:inst-b']]),
    traceByLease: new Map([['la', 'tree:inst-a'], ['lb', 'tree:inst-b']]),
  };
  const receipts = new Map([['wait-a', true], ['wait-b', true]]);
  // Shared coordinator also metered step 2 in /other-repo
  const facts = await ingestAgySteps(convId, {
    repo, singleRepo: false, stepRepos: new Map([[1, repo], [2, '/other-repo']]),
    receipts, localIds,
  }, caches);
  assert.equal(facts.length, 2);
  assert.equal(facts[0].payload.single_repo, false);
  assert.equal(facts[0].payload.boundary_steps, undefined);
  assert.equal(facts[1].payload.bbx_calls.length, 2);

  const fullFacts = [
    ...facts,
    { kind: 'occ_instance', source: 'fixture', fact_id: 'ia', repo, ts,
      payload: { instance_id: 'inst-a', created_at: ts, target_ref: 'refs/heads/feat/alpha', reviews: [] } },
    { kind: 'occ_instance', source: 'fixture', fact_id: 'ib', repo, ts,
      payload: { instance_id: 'inst-b', created_at: ts, target_ref: 'refs/heads/feat/beta', reviews: [] } },
    { kind: 'occ_run', source: 'fixture', fact_id: 'ra', repo, ts,
      payload: { run_id: 'run-a', instance_id: 'inst-a', created_at: ts,
        slices: { sa: { generation: 1, lease: { ...ticketA, state: 'ACTIVE' }, rounds: [] } } } },
    { kind: 'occ_run', source: 'fixture', fact_id: 'rb', repo, ts,
      payload: { run_id: 'run-b', instance_id: 'inst-b', created_at: ts,
        slices: { sb: { generation: 1, lease: { ...ticketB, state: 'ACTIVE' }, rounds: [] } } } },
    { kind: 'ledger_occ_op', source: 'fixture', fact_id: 'owa', repo, ts: at(1),
      payload: { component: 'worktree_occ', action: 'wait', event_id: 'wait-a' } },
    { kind: 'ledger_occ_op', source: 'fixture', fact_id: 'owb', repo, ts: at(1),
      payload: { component: 'worktree_occ', action: 'wait', event_id: 'wait-b' } },
    { kind: 'ledger_agy_step', source: 'fixture', fact_id: 's1', repo, ts: at(1),
      payload: { event_id: 's1', provider: 'agy', action: 'agy_response', conv_id: convId, step_index: 1,
        step_ts: at(1), metrics: { input_tokens: 17 } } },
    { kind: 'ledger_agy_step', source: 'fixture', fact_id: 's2', repo: '/other-repo', ts: at(2),
      payload: { event_id: 's2', provider: 'agy', action: 'agy_response', conv_id: convId, step_index: 2,
        step_ts: at(2), metrics: { input_tokens: 9 } } },
  ];
  const linked = correlateFacts({ repo, facts: fullFacts });
  const grant = linked.grants.agy.get(convId);
  assert.deepEqual(grant, { full: false, allowedSteps: new Set([1]) });
  const step1 = linked.steps.find(s => s.step_index === 1);
  assert.equal(step1.trace_id, 'unbound_stream');
  assert.deepEqual(step1.refs.map(r => r.instance_id).sort(), ['inst-a', 'inst-b']);
  const detail = await sliceAgyTrajectory(convId, grant, caches);
  assert.deepEqual(detail.steps.map(s => [s.step_index, s.summary]), [[1, 'bbx_wait'], [1, 'bbx_wait']]);
  assert.doesNotMatch(JSON.stringify(detail), /SHARED_COORD_USER_SECRET|DUAL_WAIT_PRIVATE_PROSE/);
});
