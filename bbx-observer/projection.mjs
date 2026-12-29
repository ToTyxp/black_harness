const TURN_TIMEOUT_EXIT_CODE = 124;
const scalar = valid => value => valid(value) ? value : undefined;
const boolean = scalar(value => typeof value === 'boolean');
const identifier = scalar(value => typeof value === 'string' && /^[A-Za-z0-9][A-Za-z0-9._-]{0,119}$/.test(value));
const detailId = scalar(value => typeof value === 'string' && /^(?!.*[.][.])[A-Za-z0-9][A-Za-z0-9._-]{0,119}$/.test(value));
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
  agy_lead_session_id: nullable(identifier),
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
      if (Object.hasOwn(input, key) || !Object.hasOwn(input, legacy)) continue;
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
