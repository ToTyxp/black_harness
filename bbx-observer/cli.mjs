import { deepStrictEqual } from 'node:assert/strict';
import { resolve } from 'node:path';
import { createReaderCaches, readPool, readRepos, readTraceReplay, readTraceSnapshot } from './reader.mjs';
import { assertTopologicalDag, count, FlowNode, publicError, QueryError, rate } from './projection.mjs';

const categories = { occ_instance: 'instances', occ_merge: 'merges', occ_run: 'runs',
  occ_delegation: 'delegations', ledger_turn: 'ledger_turns', ledger_agy_step: 'agy_steps',
  ledger_hook: 'hooks', ledger_occ_op: 'occ_ops' };
const times = ['setup_ms', 'exec_ms', 'postcheck_ms'];
const usage = ['input_tokens', 'cached_input_tokens', 'output_tokens', 'reasoning_tokens',
  'queue_wait_ms', 'ttft_ms', 'decode_ms'];
const counters = ['step_count', 'compaction_count', 'subagent_spawns', 'approval_green', 'approval_red', 'tier_retries'];
const turnKey = t => JSON.stringify([t.session_id, t.turn_id]);
function check(ok, code) {
  if (!ok) throw new QueryError(code);
}
function claim(set, key) {
  check(!set.has(key), 'DUPLICATE_ACCOUNTING');
  set.add(key);
}

function checkTotals(actual, rows, fields, zero = []) {
  for (const field of [...fields, ...zero]) {
    const validate = field.endsWith('_ms') ? rate : count;
    const values = rows.map(r => validate(r[field])).filter(v => v !== undefined);
    const expected = values.length || zero.includes(field) ? values.reduce((a, b) => a + b, 0) : null;
    check(actual[field] === expected, 'BILL_MISMATCH');
  }
}

// Count raw nested records even when their containing run or instance was orphaned.
function auditFacts({ snapshot, facts }, owners) {
  const { raw_counts: raw, accounted_counts: accounted, orphan_facts, traces } = snapshot;
  const orphans = new Map(), reasons = new Map();
  const missing = Object.fromEntries(Object.keys(accounted).map(k => [k, 0]));
  for (const { fact_id, reason_code } of orphan_facts) {
    check(reason_code && !orphans.has(fact_id) && !owners.has(fact_id), 'INVALID_ORPHAN');
    orphans.set(fact_id, reason_code);
    reasons.set(reason_code, (reasons.get(reason_code) ?? 0) + 1);
  }
  const rounds = new Set(), attempts = new Set(), reviews = new Map();
  for (const graph of traces) {
    for (const n of graph.nodes) {
      if (n.kind === 'local_gate') claim(rounds, JSON.stringify([n.run_id, n.slice_id, n.round]));
      if (n.kind === 'review_preflight' && n.round) reviews.set(`${n.instance_id}:${n.round}`, n);
    }
    for (const a of graph.attempts) claim(attempts, JSON.stringify([a.node_id, a.attempt_id]));
  }
  const seen = new Set();
  for (const { fact_id, kind, payload: p } of facts) {
    claim(seen, fact_id);
    const orphan = orphans.has(fact_id);
    check(orphan || owners.has(fact_id), 'UNACCOUNTED_FACT');
    if (orphan) {
      missing[categories[kind]]++;
      if (kind.startsWith('ledger_')) missing.ledger_events++;
    }
    if (kind === 'occ_instance' || kind === 'occ_merge') {
      const history = kind === 'occ_merge';
      for (const r of (history ? p.history : p)?.reviews ?? []) {
        if (orphan) missing[history ? 'history_reviews' : 'reviews']++;
        else check(reviews.has(`${p.instance_id}:${r.round}`), 'MISSING_REVIEW');
      }
    }
    if (kind !== 'occ_run') continue;
    for (const [sid, item] of Object.entries(p.slices)) {
      for (const [index, row] of item.rounds.entries()) {
        const states = { ...row.attempt_states, ...row.context_attempt_states };
        const ids = new Set([...(row.started_attempt_ids ?? []), ...(row.turn?.started_attempt_ids ?? []),
          ...(row.turn?.metrics?.started_attempt_ids ?? []), ...Object.keys(states).filter(k => states[k] === 'started')]);
        if (orphan) missing.slice_rounds++;
        else check(rounds.delete(JSON.stringify([p.run_id, sid, index + 1])), 'MISSING_ROUND');
        for (const id of ids) {
          if (states[id] === 'unused') continue;
          if (orphan) missing.started_attempts++;
          else check(attempts.delete(JSON.stringify([`worker_infer:${p.run_id}:${sid}:r${index + 1}`, id])), 'MISSING_ATTEMPT');
        }
      }
    }
  }
  check(!rounds.size && !attempts.size && seen.size === owners.size + orphans.size, 'EXTRA_FACT');
  for (const [key, value] of Object.entries(accounted)) {
    check(raw[key] === value + missing[key], 'FACT_COUNT_MISMATCH');
  }
  check(facts.length && owners.size, 'EMPTY_BASELINE');
  return { orphan_counts: missing, orphan_reasons: Object.fromEntries(reasons),
    connection_rate: owners.size / facts.length };
}

// Reconstruct execution batches from the persisted publications, independently of node totals.
function auditJoins(run, nodes) {
  const landing = run.landed ?? run.partial_landed;
  const pubs = run.corrupt ? [] : run.publications ?? (landing ? [landing] : []);
  const executions = new Set(), rows = [];
  for (const [index, pub] of pubs.entries()) {
    const failed = pub.first_failure?.slice_id ?? pub.first_failure;
    const members = pub.commit_map?.length ? pub.commit_map.filter(c => c.landed_oid &&
      (!pub.slice_heads || pub.slice_heads[c.slice_id] === c.landed_oid)).map(c => c.slice_id) :
      Object.keys(pub.slice_heads ?? {}).filter(s => pub.slice_heads[s] === pub.landed_oid);
    function include(sid, verify, success) {
      const round = run.slices[sid]?.rounds.at(-1);
      if (!round || !verify) return;
      const execution = verify.execution_id ?? verify.batch_id ?? round.spec?.verify_cmd ?? sid;
      const key = JSON.stringify([pub.publication_id ?? pub.landed_oid ?? index, success, execution]);
      if (executions.has(key)) return;
      executions.add(key);
      rows.push(verify);
    }
    if (pub.landed_oid) {
      const good = members.filter(s => s !== failed && run.slices[s]?.rounds.length);
      if (pub.group_verifies) for (const sid of good) include(sid, pub.group_verifies[sid], true);
      else if (good.length) include(good[0], pub.join_verify ?? pub.verify, true);
    }
    if (failed) include(failed, pub.first_failure.verify ?? pub.group_verifies?.[failed], false);
  }
  for (const field of times) {
    const sum = values => values.reduce((total, v) => total + (rate(v[field]) ?? 0), 0);
    check(sum(rows) === sum(nodes), 'JOIN_BILL_MISMATCH');
  }
}

export function auditReplay(replay) {
  const { snapshot, linked } = replay;
  const owners = new Map(), roots = new Set(), children = new Set(), steps = new Set();
  const joins = new Map(), workers = new Map(), reviews = new Map();
  for (const run of linked.runs.values()) {
    joins.set(run.run_id, []);
    for (const part of run.rounds) workers.set(`worker_infer:${run.run_id}:${part.slice_id}:r${part.round}`, part);
  }
  for (const row of linked.instances.values()) {
    for (const r of row.reviews) reviews.set(`review_infer:${row.instance_id}:r${r.round}`, r);
  }
  const events = new Map([...linked.events, ...linked.steps].map(e => [e.fact_id, e]));
  for (const graph of snapshot.traces) {
    assertTopologicalDag(graph);
    const llm = [], det = [];
    for (const node of graph.nodes) {
      FlowNode(node);
      if (node.non_billing_ref) continue;
      for (const id of node.fact_ids ?? []) {
        check(!owners.has(id), 'DUPLICATE_ACCOUNTING');
        owners.set(id, node);
      }
      if (node.exec_kind === 'det') {
        det.push(node.det_metrics);
        if (node.kind === 'join_gate' && node.run_id) joins.get(node.run_id).push(node.det_metrics);
        continue;
      }
      const metrics = node.llm_metrics;
      llm.push(metrics);
      let sources;
      if (node.kind === 'worker_infer') {
        const part = workers.get(node.id);
        check(part?.infer && part.subturns.length, 'AIR_LLM_NODE');
        sources = part.subturns.map(p => p.event ?? p.metrics ?? p);
        check(metrics.tier_retries === part.tier_retries, 'RETRY_MISMATCH');
      } else if (node.kind === 'review_infer') {
        const review = reviews.get(node.id);
        check(review && review.mode !== 'gate_only_skip', 'AIR_LLM_NODE');
        sources = review.event ? [review.event.metrics] : [];
      } else {
        const event = events.get(node.fact_ids?.[0]);
        check(event && (event.inference || event.action === 'agy_response'), 'AIR_LLM_NODE');
        if (event.action === 'agy_response') claim(steps, JSON.stringify([event.conv_id, event.step_index]));
        sources = [event.metrics];
      }
      checkTotals(metrics, sources, usage);
      for (const turn of metrics.subturns) {
        if (turn.session_id) claim(roots, turnKey(turn));
      }
      for (const child of metrics.child_turns) children.add(turnKey(child));
    }
    checkTotals(graph.bill.llm, llm, usage, counters);
    checkTotals(graph.bill.det, det, times);
  }
  for (const child of children) check(!roots.has(child), 'CHILD_DOUBLE_BILLED');
  for (const run of linked.runs.values()) auditJoins(run, joins.get(run.run_id));
  return { ...auditFacts(replay, owners), dag_cycles: 0, mixed_exec_kind_nodes: 0, air_llm_nodes: 0,
    billed_agy_steps: steps.size, codex_root_turns: roots.size, child_turns: children.size, dual_bill_ok: true };
}

async function verifyRepo(repo, now, pool) {
  const result = { repo, ok: false };
  try {
    const options = { caches: createReaderCaches(), pool };
    const replay = await readTraceReplay(repo, now, options);
    const cold = replay.snapshot;
    const warm = await readTraceSnapshot(repo, now, options);
    Object.assign(result, { raw_counts: cold.raw_counts, accounted_counts: cold.accounted_counts,
      corrupt: cold.corrupt, timing_ms: { cold: cold.timing_ms, warm: warm.timing_ms } });
    for (const key of ['traces', 'alerts', 'raw_counts', 'accounted_counts', 'orphan_facts', 'corrupt']) {
      try {
        deepStrictEqual(cold[key], warm[key]);
      } catch (error) {
        if (error.code !== 'ERR_ASSERTION') throw error;
        throw new QueryError('REPLAY_MISMATCH');
      }
    }
    Object.assign(result, { idempotent: true }, auditReplay(replay), { ok: true });
  } catch (error) {
    result.error = publicError(error);
  }
  return result;
}

export async function verify(path, now = Date.now()) {
  const repos = [];
  try {
    const paths = path ? [resolve(path)] : (await readRepos(now)).map(ref => ref.repo);
    check(paths.length, 'NO_REPOSITORIES');
    const pool = await readPool();
    for (const repo of paths) repos.push(await verifyRepo(repo, now, pool));
    return { ok: repos.every(r => r.ok), now, repos };
  } catch (error) {
    return { ok: false, now, repos, error: publicError(error) };
  }
}
