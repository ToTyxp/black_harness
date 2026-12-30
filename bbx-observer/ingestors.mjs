import { join, resolve } from 'node:path';
import { LEDGER_CACHE_MAX_BYTES, OCC_JSON_CACHE_MAX_BYTES, RETENTION_DAYS } from './config.mjs';
import { CanonicalFact, ObserverDelegation, ObserverLease, QueryError, agyDetailId, agySessionId, branch, identifier,
  localPath, positiveCount, timestamp } from './projection.mjs';
import { ByteBudgetLru, JsonlTailCursor, decode, names, roots, withFile } from './vault.mjs';

const object = value => value !== null && typeof value === 'object' && !Array.isArray(value);
const check = valid => { if (!valid) throw new QueryError('INVALID_RECORD'); };
const dayMs = 86400000;
const turnActions = new Set(['turn_complete', 'turn_failed', 'tier_retry', 'budget_rejected']);
const rejected = new Set(['SESSION_BUSY', 'POOL_BINDING_MISMATCH', 'BUDGET_REJECTED',
  'POOL_UNAVAILABLE', 'PROXY_PREFLIGHT_FAIL']);

function ledgerFact(event, source, ordinal) {
  check(object(event) && identifier(event.event_id) && timestamp(event.ts) && identifier(event.action));
  const { local_only: local = {}, metrics = {}, event_id, ts, component, correlation_id } = event;
  check(object(local) && object(metrics));
  const { raw_diag: diagnostic } = local;
  const runtime = component === 'runtime_hook' && ['post_tool_bbx', 'stop_check'].includes(event.action);
  const provider = event.provider ?? metrics.provider ?? local.provider ??
    (['codex_runner', 'codex_hook'].includes(component) ? 'codex' : runtime ? 'agy' : null);
  const failure = event.anomaly_type === 'HOOK_FAIL_CLOSED' || metrics.reason === 'HOOK_FAIL_CLOSED' ||
    diagnostic === 'HOOK_FAIL_CLOSED' || event.action === 'HOOK_FAIL_CLOSED';
  const workspaceHash = typeof local.workspace_hash === 'string' && /^[0-9a-f]{64}$/.test(local.workspace_hash)
    ? local.workspace_hash : null;
  const hashedDelegation = event.action.startsWith('delegate_') && workspaceHash !== null;
  const repo = local.repo || (failure || hashedDelegation ? null : local.workspace || null);
  if (repo === null && !failure && !hashedDelegation) return;
  check(repo === null || localPath(repo));
  const gate = event.action === 'review_gate_failed' || [metrics.reason, diagnostic, event.anomaly_type].includes('REVIEW_GATE_FAILED');
  const retry = event.action === 'turn_failed' && diagnostic === 'tier_retry';
  const action = gate ? 'review_gate_failed' : retry ? 'tier_retry' : event.action;
  const hook = failure || component === 'codex_hook' || component === 'agy_hook' ||
    action.startsWith('pre_tool_') || action.startsWith('post_tool_');
  const payload = {
    event_id, action, provider, component: component ?? null, metrics,
    correlation_id: correlation_id ?? null, preflight_event_id: event.preflight_event_id ?? metrics.preflight_event_id ?? null,
    workspace: local.workspace || repo, branch: branch(metrics.branch || local.branch) ?? null,
    instance_id: metrics.instance_id ?? local.instance_id ?? (gate ? correlation_id ?? null : null),
    run_id: metrics.run_id ?? local.run_id ?? null, slice_id: metrics.slice_id ?? local.slice_id ?? null,
    lease_id: metrics.lease_id ?? correlation_id ?? null,
    session_id: metrics.session_id || local.session_id || null, turn_id: metrics.turn_id || local.turn_id || null,
    duration_ms: event.duration_ms ?? metrics.duration_ms ?? null, exit_code: event.exit_code ?? null,
    is_anomaly: event.is_anomaly ?? false, anomaly_type: failure ? 'HOOK_FAIL_CLOSED' :
      action === 'verify_failed' && diagnostic === 'GIT_FENCE_DENY' ? 'GIT_FENCE_DENY' :
      action === 'turn_failed' && diagnostic === 'turn_loop_breaker' ? 'TURN_LOOP_BREAKER' : event.anomaly_type ?? null,
  };
  if (action === 'budget_rejected') {
    payload.reason = typeof diagnostic === 'string' && rejected.has(diagnostic.toUpperCase())
      ? diagnostic : 'budget_rejected';
  } else if (typeof diagnostic === 'string' && rejected.has(diagnostic.toUpperCase())) {
    payload.reason = diagnostic;
  }
  if (Array.isArray(event.started_attempt_ids)) payload.started_attempt_ids = event.started_attempt_ids;
  if (workspaceHash) payload.workspace_hash = workspaceHash;
  if (event.turn_started != null) payload.turn_started = event.turn_started;
  if (event.start_unknown != null) payload.start_unknown = event.start_unknown;
  if (provider === 'agy' && component !== 'codex_hook') {
    payload.conv_id = local.conversation_id ?? metrics.conversation_id ?? null;
    if (runtime) {
      payload.workspace = localPath(local.workspace) ?? null;
      payload.target_known = !!localPath(local.repo);
      if (action === 'post_tool_bbx' && typeof event.idempotency_key === 'string' &&
          event.idempotency_key.startsWith('sess_ptr_')) payload.session_pointer = true;
      const id = payload.conv_id;
      if (action === 'stop_check' && event.exit_code === 0 && agyDetailId(id) &&
          event.idempotency_key === `plan_sess_${id}` && local.repo === local.workspace &&
          diagnostic === join(roots().brain, id)) {
        payload.plan = join(diagnostic, 'implementation_plan.md');
      }
    }
    if (typeof metrics.tool_name === 'string') payload.tool_name = metrics.tool_name;
    if (Number.isSafeInteger(metrics.step_index)) payload.step_index = metrics.step_index;
  }
  let kind;
  if (action === 'agy_response') {
    check(provider === 'agy' && agySessionId(payload.conv_id) && timestamp(metrics.created_at));
    const match = typeof event.idempotency_key === 'string' && /(?:^|:)(\d+)$/.exec(event.idempotency_key);
    check(match);
    payload.step_index = Number(match[1]);
    payload.step_ts = metrics.created_at;
    kind = 'ledger_agy_step';
  } else if (hook) kind = 'ledger_hook';
  else if (action === 'budget_rejected' && provider === null && component !== 'codex_runner') {
    kind = 'ledger_occ_op';
  } else if (turnActions.has(action)) {
    check(provider === 'codex');
    kind = 'ledger_turn';
  } else kind = 'ledger_occ_op';
  // Host identity groups hook diagnostics only. It never supplies a rollout or AGY grant.
  if (kind === 'ledger_hook') payload.host_session_id = agySessionId(local.conversation_id ?? metrics.conversation_id) ?? null;
  return CanonicalFact({ kind, fact_id: `${source}:${ordinal}:${event_id}`, source, repo, ts, payload });
}

async function readDay(path, source, cache) {
  // A cursor has one owner during a scan. A concurrent reader can safely build a cold copy.
  const prior = cache.get(path);
  cache.delete(path);
  const cursor = prior?.cursor ?? new JsonlTailCursor();
  let facts = prior?.facts ?? [], invalid = prior?.invalid ?? 0, oversized = prior?.oversized ?? 0;
  const result = await cursor.scan(path, line => {
    if (line.error) return;
    try {
      const fact = ledgerFact(line.value, source, line.ordinal);
      if (fact) facts.push(fact);
    } catch (error) {
      if (!(error instanceof QueryError)) throw error;
      invalid++;
    }
  }, () => { facts = []; invalid = 0; oversized = 0; });
  invalid += result.invalid_json;
  oversized += result.oversized_line;
  const day = { cursor, facts, invalid, oversized };
  cache.set(path, day, Buffer.byteLength(path) + Buffer.byteLength(JSON.stringify(cursor.checkpoint)) +
    facts.reduce((sum, fact) => sum + Buffer.byteLength(JSON.stringify(fact)), 64));
  return day;
}

// The reader can retain the supplied caches between snapshots or discard them for a cold replay.
export async function ingestLedger(now = Date.now(), retentionDays = RETENTION_DAYS,
  cache = new ByteBudgetLru(LEDGER_CACHE_MAX_BYTES)) {
  check(Number.isFinite(Number(now)) && positiveCount(retentionDays));
  const facts = [], unassigned = [];
  const rawCounts = { ledger_files: 0, ledger_lines: 0, ledger_events: 0, ledger_turns: 0,
    agy_steps: 0, hooks: 0, occ_ops: 0, unassigned_hooks: 0 };
  const corrupt = { events: 0, oversized_line: 0 };
  const counters = { ledger_turn: 'ledger_turns', ledger_agy_step: 'agy_steps', ledger_hook: 'hooks', ledger_occ_op: 'occ_ops' };
  const folder = resolve(roots().logs, 'events');
  for (let i = retentionDays - 1; i >= 0; i--) {
    const name = new Date(Number(now) - i * dayMs).toISOString().slice(0, 10) + '.jsonl';
    let day;
    try {
      day = await readDay(join(folder, name), 'events/' + name, cache);
    } catch (error) {
      if (error.code === 'ENOENT') continue;
      throw error;
    }
    rawCounts.ledger_files++;
    rawCounts.ledger_lines += day.cursor.checkpoint.ordinal;
    corrupt.events += day.invalid + day.oversized;
    corrupt.oversized_line += day.oversized;
    for (const fact of day.facts) {
      if (fact.repo === null) {
        unassigned.push(fact);
        if (fact.kind === 'ledger_hook') rawCounts.unassigned_hooks++;
      } else {
        facts.push(fact);
        rawCounts.ledger_events++;
        rawCounts[counters[fact.kind]]++;
      }
    }
  }
  return { facts, rawCounts, corrupt, unassigned };
}

function readRecord(path, cache, run = false) {
  // Revalidate ownership and hard-link pairing even when the decoded JSON is cached.
  return withFile(path, async (stat, range) => {
    const { dev, ino, size, mtimeMs, ctimeMs } = stat;
    const version = [dev, ino, size, mtimeMs, ctimeMs].join(':');
    const cached = cache.get(path);
    if (cached?.version === version) return cached;
    check(size <= (run ? 64 : 16) * 1024 * 1024);
    const row = decode(await range(0, size));
    check(object(row));
    const entry = { row, version, inode: `${dev}:${ino}`, updated: stat.mtime.toISOString() };
    cache.set(path, entry, size + Buffer.byteLength(path) + 256);
    return entry;
  });
}

function reviewCount(row) {
  const reviews = row.reviews ?? [];
  check(Array.isArray(reviews) && reviews.every(r => object(r) && positiveCount(r.round) &&
    identifier(r.reviewed_sha) && ['PASS', 'ISSUES_FOUND'].includes(r.verdict) && typeof r.intent_aligned === 'boolean'));
  return reviews.length;
}

function countRun(row) {
  check(object(row.slices) && (!row.target_ref || branch(row.target_ref)));
  let rounds = 0, attempts = 0;
  for (const [id, slice] of Object.entries(row.slices)) {
    check(identifier(id) && object(slice) && Array.isArray(slice.rounds));
    for (const round of slice.rounds) {
      check(object(round));
      rounds++;
      const states = { ...round.attempt_states, ...round.context_attempt_states };
      const started = new Set(Object.keys(states).filter(key => states[key] === 'started'));
      for (const ids of [round.started_attempt_ids, round.turn?.started_attempt_ids, round.turn?.metrics?.started_attempt_ids]) {
        if (ids == null) continue;
        check(Array.isArray(ids) && ids.every(id => typeof id === 'string' && id.length > 0));
        for (const id of ids) if (states[id] !== 'unused') started.add(id);
      }
      const prior = round.prior_turn_ids ?? round.turn?.prior_turn_ids ?? [];
      // OCC stores attempt_id → turn_id. Positional arrays retain their original ordering.
      check(Array.isArray(prior) ? prior.every(identifier) : object(prior) &&
        Object.entries(prior).every(([attempt, tid]) => attempt.length > 0 && (tid === null || identifier(tid))));
      attempts += started.size;
    }
  }
  return { rounds, attempts };
}

function delegation(row, updated) {
  const iso = seconds => {
    check(Number.isFinite(seconds) && Number.isFinite(new Date(seconds * 1000).getTime()));
    return new Date(seconds * 1000).toISOString();
  };
  const updated_at = row.updated_ts == null ? row.updated_at ?? updated : iso(row.updated_ts);
  const created_at = row.created_ts == null ? row.created_at ?? null : iso(row.created_ts);
  const ended_at = row.state === 'ACTIVE' ? null : row.ended_at ?? updated_at;
  const payload = { ...row, created_at, updated_at, ended_at };
  const projected = ObserverDelegation(payload);
  check(projected?.delegation_id && projected.child_branch && projected.state && projected.generation &&
    (row.parent_branch == null || projected.parent_branch) && (ended_at === null || timestamp(ended_at)));
  return payload;
}

export async function ingestOcc({ primary, root }, cache = new ByteBudgetLru(OCC_JSON_CACHE_MAX_BYTES)) {
  const facts = [], leases = [];
  const rawCounts = { files: 0, instances: 0, reviews: 0, merges: 0, history_files: 0, history_reviews: 0,
    runs: 0, slice_rounds: 0, started_attempts: 0, delegations: 0, leases: 0 };
  const corrupt = { branches: 0, merges: 0, runs: 0, delegations: 0, leases: 0 };
  const invalidParents = [], legacyReceipts = [];
  const result = { facts, rawCounts, corrupt, leases, invalidParents, legacyReceipts };
  if (root === null) return result;
  check(localPath(primary) && localPath(root));
  const damaged = new Set(), inodes = new Set();
  function emit(kind, source, payload, ts) {
    facts.push(CanonicalFact({ kind, fact_id: 'occ:' + source, source, repo: primary, ts: ts ?? null, payload }));
  }
  async function scan(folder, field, visit) {
    const archived = ['runs', 'delegations', 'delegation_branches'].includes(folder);
    const seen = new Set();
    for (const dir of archived ? [folder, 'archive/' + folder] : [folder]) {
      for (const name of await names(join(root, dir))) {
        if (!name.endsWith('.json')) continue;
        if (folder === 'leases' && !damaged.has(name.split('+', 1)[0])) continue;
        rawCounts.files++;
        if (folder !== 'delegation_branches' && seen.has(name)) continue;
        seen.add(name);
        const source = dir + '/' + name;
        try {
          const entry = await readRecord(join(root, source), cache, folder === 'runs');
          if (folder === 'delegation_branches') {
            if (inodes.has(entry.inode)) continue;
            inodes.add(entry.inode);
          }
          await visit(entry.row, source, entry.updated, name);
        } catch (error) {
          if (!(error instanceof QueryError) && !['ENOENT', 'EACCES', 'EPERM', 'ELOOP', 'ENOTDIR'].includes(error.code)) throw error;
          corrupt[field]++;
          if (folder === 'runs') damaged.add(name.slice(0, -5));
        }
      }
    }
  }
  for (const folder of ['instances', 'delegation_branches']) {
    await scan(folder, 'branches', (row, source) => {
      check(branch(row.target_ref) && object(row.contract));
      const reviews = reviewCount(row);
      const evidence = row.gate_evidence?.instance_id === row.instance_id ? row.gate_evidence : null;
      emit('occ_instance', source, { ...row, gate_evidence: evidence }, evidence?.created_at ?? row.created_at);
      rawCounts.instances++;
      rawCounts.reviews += reviews;
    });
  }
  const histories = new Set((await names(join(root, 'merges'))).filter(name => name.endsWith('.history')));
  rawCounts.history_files = histories.size;
  rawCounts.files += histories.size;
  await scan('merges', 'merges', async (row, source, updated, name) => {
    // Receipts predating verified_sha can date a status row, but cannot authenticate
    // a history, establish a checkout alias or authorize any trajectory or report.
    if (!Object.hasOwn(row, 'verified_sha')) {
      const merged_at = row.merged_at ?? updated;
      check(identifier(row.instance_id) && branch(row.target_ref) && timestamp(merged_at));
      check(Array.isArray(row.run_ids) && row.run_ids.every(identifier));
      legacyReceipts.push({ instance_ref: row.instance_id, target_ref: row.target_ref,
        merged_at, run_ids: row.run_ids, reviews: [] });
      return;
    }
    const historyName = name.slice(0, -5) + '.history';
    let history = null, reviews = 0;
    if (histories.delete(historyName)) {
      try {
        const { row: candidate } = await readRecord(join(root, 'merges', historyName), cache);
        check(['target_ref', 'instance_id', 'verified_sha'].every(k => typeof row[k] === 'string' && candidate[k] === row[k]));
        check(timestamp(candidate.merged_at));
        reviews = reviewCount(candidate);
        history = candidate;
      } catch (error) {
        if (!(error instanceof QueryError) && !['ENOENT', 'EACCES', 'EPERM', 'ELOOP', 'ENOTDIR'].includes(error.code)) throw error;
        corrupt.merges++;
      }
    }
    const merged_at = history?.merged_at ?? row.merged_at ?? updated;
    emit('occ_merge', source, { ...row, reviews: [], history, merged_at }, merged_at);
    rawCounts.merges++;
    rawCounts.history_reviews += reviews;
  });
  corrupt.merges += histories.size;
  await scan('runs', 'runs', (row, source, updated, name) => {
    check(name === row.run_id + '.json');
    const { rounds, attempts } = countRun(row);
    emit('occ_run', source, row, row.ended_at ?? updated);
    rawCounts.runs++;
    rawCounts.slice_rounds += rounds;
    rawCounts.started_attempts += attempts;
    if (row.pending_landing != null && row.pending_f3_landing != null) {
      corrupt.runs++;
      damaged.add(row.run_id);
    }
  });
  await scan('delegations', 'delegations', (row, source, updated) => {
    if (row.parent_branch != null && !branch(row.parent_branch)) {
      // Keep diagnostic state without introducing a parent edge or a read grant.
      const projected = ObserverDelegation(delegation({ ...row, parent_branch: null }, updated));
      invalidParents.push({ ...projected, child_instance_id: identifier(row.child_instance_id) ?? null });
      corrupt.delegations++;
      return;
    }
    const payload = delegation(row, updated);
    emit('occ_delegation', source, payload, payload.created_at);
    rawCounts.delegations++;
  });
  if (damaged.size) await scan('leases', 'leases', (row, source, updated, name) => {
    const lease = ObserverLease(row);
    check(lease?.lease_id && lease.generation && lease.branch && lease.slice_id && lease.state &&
      damaged.has(lease.run_id) && name === `${lease.run_id}+${lease.slice_id}.json`);
    leases.push(Object.freeze(lease));
    rawCounts.leases++;
  });
  return result;
}
