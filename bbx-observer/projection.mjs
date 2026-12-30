const TURN_TIMEOUT_EXIT_CODE = 124;
const scalar = valid => value => valid(value) ? value : undefined;
const boolean = scalar(value => typeof value === 'boolean');
const identifier = scalar(value => typeof value === 'string' && /^[A-Za-z0-9][A-Za-z0-9._-]{0,119}$/.test(value));
const commitOid = value => typeof value === 'string' && /^(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})$/.test(value)
  ? value.toLowerCase() : undefined;
const agySessionId = scalar(value => typeof value === 'string' && /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/.test(value));
const detailId = scalar(value => typeof value === 'string' && /^(?!.*[.][.])[A-Za-z0-9][A-Za-z0-9._-]{0,119}$/.test(value));
const agyDetailId = scalar(value => typeof value === 'string' && /^(?!.*[.][.])[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/.test(value));
const ruleId = scalar(value => typeof value === 'string' && /^[A-Za-z0-9][A-Za-z0-9:._-]{0,119}$/.test(value));
const checked = project => value => {
  const result = project(value);
  if (result === undefined) throw new Error('INVALID_STATUS');
  return result;
};
const sessionRef = checked(scalar(value => typeof value === 'string' && /^[0-9a-f]{64}$/.test(value)));
export const branch = scalar(value => typeof value === 'string'
  && !/^(?:HEAD$|refs\/)/.test(value.replace(/^refs\/heads\//, ''))
  && !value.includes('..') && !value.endsWith('.')
  && value.split('/').every(part => /^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$/.test(part) && !part.endsWith('.lock')));
const isCount = value => Number.isSafeInteger(value) && value >= 0;
const count = scalar(isCount);
const positiveCount = scalar(value => isCount(value) && value > 0);
const signedInt = scalar(Number.isSafeInteger);
const rate = scalar(value => Number.isFinite(value) && value >= 0);
const ratio = scalar(value => Number.isFinite(value) && value >= 0 && value <= 1);
const timestamp = scalar(value => typeof value === 'string'
  && /^[0-9]{4}-[0-9]{2}-[0-9]{2}(?:T(?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9](?:[.][0-9]+)?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])?)?$/.test(value)
  && !value.startsWith('0000-') && Number.isFinite(Date.parse(value))
  && new Date(value.slice(0, 10)).toISOString().startsWith(value.slice(0, 10)));
const textLimit = 4096;
const shortText = scalar(value => typeof value === 'string' && value.length <= textLimit && !value.includes('\0'));
const repoName = scalar(value => shortText(value) && !['.', '..'].includes(value) && !/[/\\]/.test(value));
const localPath = scalar(value => shortText(value) && value.startsWith('/') && !value.split('/').includes('..'));
const oneOf = options => scalar(value => options.includes(value));
const nullable = project => value => value === null ? null : project(value);
const sequence = project => values => {
  if (!Array.isArray(values)) return undefined;
  const result = values.map(project);
  return result.includes(undefined) ? undefined : result;
};
const statusRows = project => values => {
  const result = sequence(project)(values);
  if (result === undefined) throw new Error('INVALID_STATUS');
  return result;
};
const rows = project => values => Array.isArray(values)
  ? values.map(project).filter(row => row !== undefined) : undefined;
const record = (schema, required) => input => {
  if (!input || typeof input !== 'object' || Array.isArray(input)) return undefined;
  if (required?.some(key => !Object.hasOwn(input, key))) return undefined;
  const result = {};
  for (const [key, project] of Object.entries(schema)) {
    if (!Object.hasOwn(input, key)) continue;
    const value = project(input[key]);
    if (required && value === undefined) return undefined;
    if (value !== undefined) result[key] = value;
  }
  return result;
};

const ObserverPhase = record({
  kind: oneOf(["plan", "dispatch", "wait_child", "wait_user", "merge", "review"]),
  started_at: timestamp,
  ended_at: nullable(timestamp),
}, ["kind", "started_at"]);

const ObserverReviewRecord = record({
  mode: oneOf(["gate_only_skip", "incremental", "trunk_final"]),
  round: positiveCount,
  verdict: oneOf(["PASS", "ISSUES_FOUND"]),
  intent_aligned: boolean,
  reviewed_sha: identifier,
  started_at: nullable(timestamp),
  ended_at: nullable(timestamp),
  preflight_gate_ms: nullable(count),
  review_llm_ms: nullable(count),
  detail_id: nullable(detailId),
}, ["mode", "round", "verdict", "intent_aligned", "reviewed_sha"]);

const ObserverBranch = record({
  created_at: nullable(timestamp),
  branch: branch,
  base_ref: branch,
  child_wt: localPath,
  coordinator: oneOf(["agy", "codex"]),
  parent_branch: nullable(branch),
  delegation_id: nullable(identifier),
  reviews: sequence(ObserverReviewRecord),
  merged_children: sequence(branch),
  merged_at: nullable(timestamp),
  agy_lead_session_id: nullable(agyDetailId),
  phases: sequence(ObserverPhase),
  instance_ref: nullable(identifier),
}, ["branch", "base_ref", "child_wt", "coordinator"]);

const ObserverSliceSummary = record({
  slice_id: identifier,
  round: count,
  started_at: nullable(timestamp),
  ended_at: nullable(timestamp),
  session_id: nullable(identifier),
  exit_code: nullable(signedInt),
  fence_ok: nullable(boolean),
  absorbed: boolean,
  verify_ok: nullable(boolean),
  verify_reason: nullable(identifier),
  approval_red: count,
  denial_rules: sequence(ruleId),
  subagent_spawns: count,
  has_assumptions: boolean,
  cache_hit_rate: nullable(ratio),
  compaction_count: count,
  anomaly_type: nullable(oneOf(["GIT_FENCE_DENY", "TURN_TIMEOUT", "TURN_LOOP_BREAKER"])),
  tier_retries: count,
  event_id: nullable(identifier),
}, ["slice_id", "round"]);

const ObserverWorkerRound = record({
  slice_id: identifier,
  round: positiveCount,
  event_id: nullable(identifier),
  audit_event_ids: sequence(identifier),
  session_id: nullable(identifier),
  approval_red: count,
}, ["slice_id", "round", "event_id", "audit_event_ids", "session_id", "approval_red"]);

const ObserverReadTurn = record({
  ts: timestamp,
  policy_id: oneOf(["guard:rpc_roles.exec.readonly", "guard:rpc_roles.exec.cow"]),
  duration_ms: count,
  session_id: nullable(identifier),
  subagent_spawns: count,
  workspace: nullable(localPath),
  branch: nullable(branch),
  exit_code: nullable(signedInt),
  approval_red: count,
  denial_rules: sequence(ruleId),
  event_id: nullable(identifier),
}, ["ts", "policy_id", "duration_ms"]);

const mergeHistorySchema = {
  child_wt: nullable(localPath),
  created_at: nullable(timestamp),
  base_ref: nullable(branch),
  reviews: sequence(ObserverReviewRecord),
  merged_at: timestamp,
  delegation_id: nullable(identifier),
};

export function mergeHistoryFields(history) {
  // Keep raw reviews for detail lookup until the public projection.
  const fields = {};
  for (const key of Object.keys(mergeHistorySchema)) fields[key] = history[key];
  fields.delegation_id ??= null;
  return fields;
}

const ObserverMerge = record({
  ...mergeHistorySchema,
  verified_sha: nullable(identifier),
  target_ref: nullable(branch),
  main_after: nullable(identifier),
  run_ids: sequence(identifier),
  dest_ref: nullable(branch),
  instance_ref: nullable(identifier),
  parent_instance_ref: nullable(identifier),
}, ["merged_at"]);

export function goalSummary(value) {
  if (typeof value !== 'string' || value.includes('\0')) return undefined;
  if (value.length <= textLimit) return value;
  let summary = '';
  for (const character of value) {
    if (summary.length + character.length >= textLimit) break;
    summary += character;
  }
  return summary + '…';
}

const ObserverRun = record({
  run_id: identifier,
  goal: shortText,
  staged_slices: count,
  ready_slices: count,
  total_slices: count,
  last_event: identifier,
  updated_at: timestamp,
  target_ref: nullable(branch),
  slices: nullable(statusRows(ObserverSliceSummary)),
  instance_ref: nullable(identifier),
  worker_rounds: sequence(ObserverWorkerRound),
}, ["run_id", "goal", "staged_slices", "total_slices", "last_event", "updated_at"]);

export const ObserverLease = record({
  detail: oneOf(["DEPENDENCY_WAIT"]),
  lease_id: identifier,
  state: oneOf(["ACTIVE", "SUBMITTED", "UNKNOWN"]),
  branch: branch,
  run_id: identifier,
  slice_id: identifier,
  generation: positiveCount,
});

const ObserverDelegation = record({
  created_at: nullable(timestamp),
  ended_at: nullable(timestamp),
  delegation_id: identifier,
  generation: positiveCount,
  parent_branch: branch,
  child_branch: branch,
  state: oneOf(["ACTIVE", "ABSORBED", "ESCALATED", "ABORTED"]),
  frozen_draft_sha: nullable(identifier),
  merged_oid: nullable(identifier),
  takeover_oid: nullable(identifier),
  open_child_leases: count,
  unknown_child_leases: count,
  child_instance_ref: nullable(identifier),
  parent_instance_ref: nullable(identifier),
  updated_at: nullable(timestamp),
});

const ObserverWorktreeStatus = record({
  checkout_paths: statusRows(localPath),
  runs: statusRows(ObserverRun),
  merges: statusRows(ObserverMerge),
  leases: rows(ObserverLease),
  delegations: rows(ObserverDelegation),
  corrupt_runs: count,
  corrupt_merges: count,
  corrupt_delegations: count,
  branches: statusRows(ObserverBranch),
  corrupt_branches: count,
});

const ObserverEvent = record({
  branch: nullable(branch),
  subagent_spawns: count,
  event_id: nullable(identifier),
  ts: nullable(timestamp),
  component: nullable(identifier),
  action: nullable(identifier),
  exit_code: nullable(signedInt),
  is_anomaly: nullable(boolean),
  anomaly_type: nullable(identifier),
  approval_red: nullable(count),
  denial_rules: nullable(sequence(ruleId)),
  instance_ref: nullable(identifier),
  session_ref: nullable(sessionRef),
  session_id: nullable(checked(detailId)),
});

const ObserverLedgerSnapshot = record({
  events: rows(ObserverEvent),
  corrupt_events: count,
  read_turns: statusRows(ObserverReadTurn),
});

// Rollback pools use write keys. Only an absent worker key permits reading its legacy value.
function poolRecord(schema, legacyKeys) {
  const project = record(schema);
  const aliases = Object.entries(legacyKeys);
  return input => {
    if (input == null) return undefined;
    let source = input;
    for (const [key, legacy] of aliases) {
      if (Object.hasOwn(input, key)) {
        if (input[key] == null || schema[key](input[key]) === undefined) throw new Error('INVALID_STATUS');
        continue;
      }
      if (!Object.hasOwn(input, legacy)) continue;
      if (source === input) source = { ...input };
      source[key] = input[legacy];
    }
    return project(source);
  };
}

const LiveTurnPublic = poolRecord({
  session_id: nullable(identifier),
  turn_id: nullable(identifier),
  step_count: nullable(count),
  elapsed_sec: nullable(rate),
  last_tool_kind: nullable(identifier),
  effort: nullable(identifier),
  subagent_spawns: nullable(count),
  tok_per_sec: nullable(rate),
  role: nullable(oneOf(["exec", "review", "worker"])),
  // Sandbox access is independent of worker slot occupancy.
  sandbox: nullable(oneOf(["readonly", "cow", "worktree"])),
  is_worker: nullable(boolean),
  branch: nullable(branch),
  slice_id: nullable(identifier),
  repo_name: nullable(repoName),
  repo: nullable(localPath),
  workspace: nullable(localPath),
  run_id: nullable(identifier),
  lease_id: nullable(identifier),
  generation: nullable(positiveCount),
}, { is_worker: 'is_write' });

const PoolLivePublic = poolRecord({
  running: boolean,
  stopping: boolean,
  active_turns: count,
  live_turns: rows(LiveTurnPublic),
  recent_tok_per_sec: nullable(rate),
  cache_hit_rate: nullable(ratio),
  max_active_turns: nullable(positiveCount),
  max_active_worker_turns: nullable(positiveCount),
  active_worker_turns: nullable(count),
  active_read_turns: nullable(count),
  queued_worker_turns: nullable(count),
  queued_read_turns: nullable(count),
}, {
  max_active_worker_turns: 'max_active_write_turns',
  active_worker_turns: 'active_write_turns',
  queued_worker_turns: 'queued_write_turns',
});

export { TURN_TIMEOUT_EXIT_CODE, ObserverRun, ObserverMerge, ObserverBranch, ObserverDelegation, ObserverReadTurn, ObserverEvent };

export function projectObserverStatus(input) {
  const worktree = ObserverWorktreeStatus(input);
  const ledger = ObserverLedgerSnapshot(input);
  if (!worktree?.runs || !worktree.merges || !ledger?.events || input.ok === false) {
    throw new Error('INVALID_STATUS');
  }
  // The server projects the protocol exit code before sending snapshots to the browser.
  for (const run of worktree.runs) {
    for (const slice of run.slices ?? []) {
      if (slice.exit_code === TURN_TIMEOUT_EXIT_CODE && !slice.anomaly_type) slice.anomaly_type = 'TURN_TIMEOUT';
    }
  }
  for (const event of ledger.events) {
    if (event.exit_code === TURN_TIMEOUT_EXIT_CODE && event.action === 'turn_failed' &&
        (!event.anomaly_type || ['NONE', 'TURN_EXEC_ERROR'].includes(event.anomaly_type))) {
      event.anomaly_type = 'TURN_TIMEOUT';
    }
  }
  return { ...worktree, ...ledger };
}

export function projectPoolLive(input) {
  const pool = PoolLivePublic(input);
  if (input?.reachable === false) throw new Error('POOL_UNREACHABLE');
  const counts = ['max_active_turns', 'max_active_worker_turns', 'active_worker_turns',
    'active_read_turns', 'queued_worker_turns', 'queued_read_turns'];
  if (pool?.running === undefined || (pool.running && (!pool.live_turns ||
      counts.some(field => pool[field] == null)))) throw new Error('INVALID_STATUS');
  pool.live_turns = (pool.live_turns ?? []).filter(turn => {
    if ((turn.lease_id == null) !== (turn.generation == null)) {
      delete turn.lease_id;
      delete turn.generation;
    }
    return Object.values(turn).some(v => v !== null);
  });
  return pool;
}

export { scalar, boolean, identifier, commitOid, agySessionId, detailId, agyDetailId, ruleId, checked, count, positiveCount, signedInt,
  rate, ratio, timestamp, shortText, localPath, oneOf, nullable, sequence, record };

export class QueryError extends Error {
  constructor(code) {
    super(code);
    this.code = code;
  }
}

export function publicError(error) {
  return error instanceof QueryError && /^[A-Z][A-Z0-9_]{0,79}$/.test(error.code)
    ? error.code : 'INVALID_STATUS';
}

const object = value => value !== null && typeof value === 'object' && !Array.isArray(value)
  && [Object.prototype, null].includes(Object.getPrototypeOf(value));
const ref = scalar(value => shortText(value) && /^\S+$/.test(value));
const requireIR = valid => { if (!valid) throw new QueryError('INVALID_TRACE'); };

// Copy JSON values so freezing a fact never freezes an ingestor's working state.
function immutable(value, ancestors = new Set()) {
  if (value === null || typeof value === 'boolean' || typeof value === 'string' || Number.isFinite(value)) return value;
  requireIR((object(value) || Array.isArray(value)) && !ancestors.has(value));
  ancestors.add(value);
  const result = Array.isArray(value)
    ? Array.from(value, item => immutable(item, ancestors))
    : Object.fromEntries(Object.entries(value).map(([key, item]) => [key, immutable(item, ancestors)]));
  ancestors.delete(value);
  return Object.freeze(result);
}

function exact(schema, required = []) {
  const project = record(schema, required);
  return input => {
    if (!object(input) || Object.keys(input).some(key => !Object.hasOwn(schema, key))) return undefined;
    return project(input);
  };
}

function factory(project) {
  return input => {
    const result = project(input);
    requireIR(result !== undefined);
    return immutable(result);
  };
}

// The payload retains source-specific evidence. Identity fields are mandatory per kind.
const factIdentity = {
  occ_instance: { instance_id: identifier },
  occ_delegation: { delegation_id: identifier },
  occ_run: { run_id: identifier },
  occ_merge: { instance_id: identifier, target_ref: branch, verified_sha: identifier },
  ledger_turn: { event_id: identifier },
  ledger_agy_step: { event_id: identifier, conv_id: agySessionId, step_index: count },
  ledger_hook: { event_id: identifier },
  ledger_occ_op: { event_id: identifier },
  agy_header: { conv_id: agyDetailId },
  agy_step_meta: { conv_id: agyDetailId, step_index: count },
  codex_session_meta: { session_id: identifier },
  codex_turn_span: { session_id: identifier, turn_id: identifier },
};
const factEnvelope = exact({
  fact_id: ref, source: ref, kind: oneOf(Object.keys(factIdentity)), repo: nullable(localPath),
  ts: nullable(timestamp), payload: scalar(object),
}, ['fact_id', 'source', 'kind', 'payload']);

const verifiedFacts = new WeakSet();

export function CanonicalFact(input) {
  if (verifiedFacts.has(input)) return input;
  const fact = factEnvelope(input);
  requireIR(fact);
  const identity = factIdentity[fact.kind];
  requireIR(record(identity, Object.keys(identity))(fact.payload));
  const frozen = immutable(fact);
  verifiedFacts.add(frozen);
  return frozen;
}

const llmTotals = {
  input_tokens: nullable(count), cached_input_tokens: nullable(count), output_tokens: nullable(count),
  reasoning_tokens: nullable(count), queue_wait_ms: nullable(rate), ttft_ms: nullable(rate),
  decode_ms: nullable(rate), step_count: count, compaction_count: count, subagent_spawns: count,
  approval_green: count, approval_red: count, tier_retries: count,
};
const detTotals = {
  setup_ms: nullable(rate), exec_ms: nullable(rate), postcheck_ms: nullable(rate), child_gate_ms: nullable(rate),
};

// A failed publication is evidence even when its staged round is ambiguous.
export function handoffDiagnostic(pub, sid) {
  const d = pub?.conflict_diagnostics?.[sid];
  if (!d || (pub.mode != null && pub.mode !== 'handoff') || pub.slice_heads?.[sid] != null ||
      (Array.isArray(pub.conflicted_slices) && !pub.conflicted_slices.includes(sid))) return;
  if (d.verify?.ok === false || (d.verify == null && d.ok === false &&
      ['API_PIN_DRIFT', 'BATCH_CONFLICT', 'EMPTY_DELTA'].includes(d.code))) return d;
}

export function handoffRound(pub, sid, itemOrRounds, extraPostBases = []) {
  const diagnostic = handoffDiagnostic(pub, sid);
  const item = Array.isArray(itemOrRounds) ? { rounds: itemOrRounds } : itemOrRounds;
  if (!diagnostic || !Array.isArray(item?.rounds)) return;
  const source = diagnostic.source_oid ?? diagnostic.pinned_oid;
  const cutoff = Date.parse(pub.landed_at ?? pub.ended_at);
  const postBases = new Set((Array.isArray(extraPostBases) ? extraPostBases : [])
    .filter(oid => identifier(oid) && oid !== pub.current_tip));
  if (identifier(pub.landed_oid) && pub.landed_oid !== pub.current_tip) postBases.add(pub.landed_oid);
  const rebases = [...(Array.isArray(item.rebases) ? item.rebases : []),
    item.pending_rebase, item.pending_f3_rebase].filter(Boolean);
  const postGens = rebases.filter(r => postBases.has(r.target_tip) && positiveCount(r.generation))
    .map(r => r.generation);
  const minPostGen = postGens.length ? Math.min(...postGens) : Infinity;
  let end = item.rounds.length;
  for (let i = 0; i < item.rounds.length; i++) {
    const row = item.rounds[i];
    if ((Number.isFinite(cutoff) && Date.parse(row?.started_at ?? row?.ended_at) > cutoff) ||
        postBases.has(row?.base_sha) || postBases.has(row?.expected_head_sha) ||
        (positiveCount(row?.generation) && row.generation >= minPostGen)) {
      end = i;
      break;
    }
  }
  const preRounds = item.rounds.slice(0, end);
  const candidates = preRounds.filter(row => {
    if (!identifier(row?.pinned_oid) || row.ok === false || row.fence_ok === false ||
        (row.local_verify ?? row.verify)?.ok === false || (source != null && source !== row.pinned_oid)) return false;
    if (diagnostic.lease_id != null && diagnostic.lease_id !== row.lease_id) return false;
    if (diagnostic.generation != null && diagnostic.generation !== row.generation) return false;
    if (diagnostic.round_id != null && diagnostic.round_id !== row.round_id) return false;
    return !(Date.parse(row.ended_at ?? row.started_at) > cutoff);
  });
  if (!candidates.length) return;
  if ((source != null || diagnostic.round_id != null) && candidates.length === 1) return candidates[0];
  const stagedMatches = new Set();
  const currentInPre = item.staged_round_id != null && preRounds.some(r => r?.round_id === item.staged_round_id);
  if (item.staged_round_id != null && identifier(item.staged_oid)) {
    for (const row of candidates) {
      if (row.round_id === item.staged_round_id && row.pinned_oid === item.staged_oid) stagedMatches.add(row);
    }
    if (currentInPre && !stagedMatches.size && source == null && !Number.isFinite(cutoff)) return;
  }
  const recasts = [...(Array.isArray(item.recasts) ? item.recasts : []), item.pending_recast].filter(Boolean);
  for (const entry of recasts) {
    if (!identifier(entry?.old_staged_oid)) continue;
    for (const row of candidates) {
      if (row.pinned_oid !== entry.old_staged_oid) continue;
      if (entry.old_staged_round_id != null && row.round_id !== entry.old_staged_round_id) continue;
      stagedMatches.add(row);
    }
  }
  for (const entry of rebases) {
    if (!identifier(entry?.old_staged_oid)) continue;
    for (const row of candidates) {
      if (row.pinned_oid !== entry.old_staged_oid) continue;
      if (identifier(entry.old_base_sha) && identifier(row.base_sha) && row.base_sha !== entry.old_base_sha) continue;
      if (positiveCount(entry.generation) && positiveCount(row.generation) && row.generation >= entry.generation) continue;
      stagedMatches.add(row);
    }
  }
  if (identifier(pub.landed_oid)) {
    const direct = rebases.filter(r => r.target_tip === pub.landed_oid && identifier(r.old_staged_oid));
    if (direct.length === 1) {
      const exact = [...stagedMatches].filter(row => row.pinned_oid === direct[0].old_staged_oid &&
        (!identifier(direct[0].old_base_sha) || !identifier(row.base_sha) || row.base_sha === direct[0].old_base_sha) &&
        (!positiveCount(direct[0].generation) || !positiveCount(row.generation) || row.generation < direct[0].generation));
      if (exact.length === 1) return exact[0];
    }
  }
  if (stagedMatches.size === 1) return [...stagedMatches][0];
  if (stagedMatches.size > 1 && source == null && !Number.isFinite(cutoff)) return;
  if (candidates.length === 1) return candidates[0];
  if (Number.isFinite(cutoff) && candidates.every(row => Number.isFinite(Date.parse(row.ended_at)))) {
    const latest = Math.max(...candidates.map(row => Date.parse(row.ended_at)));
    const matches = candidates.filter(row => Date.parse(row.ended_at) === latest);
    if (matches.length === 1) return matches[0];
  }
  const unsettled = candidates.filter(row => !row.join_verify && !row.failure_attribution);
  if (unsettled.length === 1) return unsettled[0];
}
const turnSummary = exact({
  session_id: identifier, turn_id: identifier, attempt_id: identifier, context_index: count,
  state: identifier, started_at: nullable(timestamp), ended_at: nullable(timestamp),
  duration_ms: nullable(rate), ...llmTotals,
}, ['turn_id']);
const llmMetrics = exact({
  ...llmTotals, provider: oneOf(['agy', 'codex']), model: nullable(shortText), effort: nullable(identifier),
  requested_tier: nullable(identifier), resolved_tier: nullable(identifier), subturns: sequence(turnSummary),
  cache_hit_rate: nullable(ratio), tok_per_sec: nullable(rate), child_turns: sequence(turnSummary),
  denial_rules: sequence(ruleId), completeness: identifier,
});
const detMetrics = exact({
  ...detTotals, gate_kind: identifier, fence_ok: nullable(boolean), verify_ok: nullable(boolean),
  verify_reason: nullable(identifier), vacuous: nullable(boolean), exit_code: nullable(signedInt),
  deliverables: sequence(shortText), read_pins_count: count, dynamic_read_pins_count: count,
  failure_class: nullable(identifier), contributing_slices: sequence(identifier),
});
const nodeFields = {
  id: ref, kind: identifier, trace_id: ref, fact_ids: sequence(ref), started_at: nullable(timestamp),
  ended_at: nullable(timestamp), status: identifier, detail_key: nullable(ref), non_billing_ref: boolean,
  instance_id: identifier, run_id: identifier, slice_id: identifier, round: positiveCount,
  delegation_id: identifier, session_id: agySessionId, turn_id: identifier, branch,
};
const nodeVariant = (kind, metrics) => exact({
  ...nodeFields, exec_kind: oneOf([kind]), [kind + '_metrics']: metrics,
}, ['id', 'kind', 'exec_kind', kind + '_metrics']);
const llmNode = nodeVariant('llm', llmMetrics);
const detNode = nodeVariant('det', detMetrics);
export const FlowNode = factory(input => input?.exec_kind === 'llm' ? llmNode(input) : detNode(input));
export const FlowEdge = factory(exact({
  from: ref, to: ref, kind: identifier, artifact_id: ref, non_billing_ref: boolean,
  failure_attribution: sequence(identifier),
}, ['from', 'to', 'kind']));
export const DualBill = factory(exact({
  llm: exact(llmTotals), det: exact(detTotals),
}, ['llm', 'det']));
export const HardAlert = factory(exact({
  code: oneOf(['LEASE_UNKNOWN', 'SECURITY_DENY', 'HARD_EXEC_FAIL', 'UNRESOLVED_BLOCK', 'CONTROL_STATE_INCOMPLETE']),
  node_id: ref, trace_id: ref, fact_id: ref, closed: boolean, ts: nullable(timestamp),
}, ['code']));
export const OrphanFact = factory(exact({
  fact_id: ref, source: ref, reason_code: identifier, candidate_count: count,
}, ['fact_id', 'source', 'reason_code', 'candidate_count']));

export function assertTopologicalDag(nodes, edges) {
  if (!Array.isArray(nodes) && nodes) ({ nodes, edges } = nodes);
  requireIR(Array.isArray(nodes) && Array.isArray(edges));
  const outgoing = new Map(), degrees = new Map();
  for (const node of nodes) {
    if (!ref(node?.id) || outgoing.has(node.id)) throw new QueryError('INVALID_NODE_ID');
    outgoing.set(node.id, []);
    degrees.set(node.id, 0);
  }
  for (const edge of edges) {
    if (!outgoing.has(edge?.from) || !degrees.has(edge?.to)) throw new QueryError('INVALID_EDGE');
    outgoing.get(edge.from).push(edge.to);
    degrees.set(edge.to, degrees.get(edge.to) + 1);
  }
  const ready = [...degrees.keys()].filter(id => degrees.get(id) === 0);
  for (const id of ready) {
    for (const next of outgoing.get(id)) {
      degrees.set(next, degrees.get(next) - 1);
      if (degrees.get(next) === 0) ready.push(next);
    }
  }
  if (ready.length !== nodes.length) throw new QueryError('DAG_CYCLE');
  return ready;
}
