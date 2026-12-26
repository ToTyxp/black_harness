import { SECURITY_DENY_THRESHOLD } from '../config.mjs';

const security = new Set(['GIT_FENCE_DENY', 'SUBAGENT_GUARD_DENY', 'guard:rpc.escalation_denied']);
const failures = new Set(['TURN_EXEC_ERROR', 'TURN_TIMEOUT', 'TURN_LOOP_BREAKER', 'REVIEW_GATE_FAILED']);
const sliceKey = (run, slice) => run && slice ? run + '/' + slice : null;

function execution(data, event) {
  const anomaly = event?.anomaly_type === 'NONE' ? null : event?.anomaly_type;
  const reason = event?.action === 'review_gate_failed' ? 'REVIEW_GATE_FAILED' : anomaly || event?.action;
  const exit = data?.exit_code ?? event?.exit_code;
  const fence = data?.fence_ok;
  const denial = [data?.anomaly_type, reason, ...(data?.denial_rules ?? []), ...(event?.denial_rules ?? [])]
    .find(rule => security.has(rule));
  // The summary and ledger project the same approvals. Rules do not add to the count.
  const count = Math.max(data?.approval_red ?? 0, event?.approval_red ?? 0, denial || event?.action === 'pre_tool_deny' ? 1 : 0);
  const failedTurn = data?.exit_code != null && exit !== 0 ||
    event?.action === 'turn_failed' && event.is_anomaly !== false;
  const failedAudit = event?.action === 'verify_failed' && fence !== true && denial === 'GIT_FENCE_DENY';
  let failure;
  if (exit != null && (reason === 'TURN_TIMEOUT' || data?.anomaly_type === 'TURN_TIMEOUT')) {
    failure = `TURN_TIMEOUT (${exit})`;
  } else if (data?.anomaly_type === 'TURN_LOOP_BREAKER') failure = data.anomaly_type;
  else if (failures.has(reason)) failure = reason;
  else if (data?.verify_ok === false) failure = data.verify_reason || 'verify_ok = false';
  else if (fence === false) failure = 'fence_ok = false';
  else if (failedAudit || (failedTurn && exit !== 130)) failure = reason || '退出码 ' + exit;
  // A prior approval refusal alone does not explain an unrelated failure.
  const blocked = failure && (security.has(reason) || data?.anomaly_type === 'GIT_FENCE_DENY');
  return { count, failure, blocked: blocked ? denial : null };
}

function executions(repo, unknown, active) {
  const events = new Map(repo.events.map(event => [event.event_id ?? event, event]));
  const seen = new Set();
  const latest = new Map();
  const sessions = new Map();
  const turns = [];
  function record(node, result, slice, round, session) {
    if (session && result.count) {
      const previous = sessions.get(session);
      const count = (previous?.count ?? 0) + result.count;
      sessions.set(session, { count, node: !previous || node.at > previous.node.at ? node : previous.node });
    }
    turns.push({ node, result, slice, round, session });
  }
  for (const lead of repo.leads) {
    for (const worker of lead.workers) {
      if (worker.kind === 'review') continue;
      const { event_id: id, slice_id, round = 0 } = worker.data;
      const history = worker.rounds ?? [];
      const current = history.at(-1);
      const terminal = current?.event_id ?? id;
      const duplicate = terminal && seen.has(terminal);
      if (terminal) seen.add(terminal);
      if (id) seen.add(id);
      const prior = [];
      for (const row of history) {
        for (const audit of row.audit_event_ids) seen.add(audit);
        if (row === current || seen.has(row.event_id)) continue;
        if (row.event_id) seen.add(row.event_id);
        prior.push(row);
      }
      const event = events.get(terminal);
      const slice = sliceKey(worker.run?.run_id, slice_id);
      if (duplicate || event?.action === 'tier_retry' || unknown.has(slice)) continue;
      if (slice) latest.set(slice, Math.max(latest.get(slice) ?? 0, round));
      const node = { lead, worker, at: worker.end ?? worker.start ?? (lead.last || null) };
      record(node, execution(worker.data, event), slice, round, worker.data.session_id);
      // Superseded workers contribute approvals, never an independent final failure.
      for (const row of prior.reverse()) {
        const event = events.get(row.event_id);
        const { count } = execution(row, event);
        const source = { lead, worker, session_id: row.session_id, event: event ?? { event_id: row.event_id },
          at: event?.ts ? Date.parse(event.ts) : null };
        record(source, { count }, slice, row.round, row.session_id);
      }
    }
  }
  for (const event of events.values()) {
    if (seen.has(event.event_id) || event.action === 'tier_retry') continue;
    const lead = event.action === 'review_gate_failed' && event.instance_ref
      ? repo.leads.find(row => row.instanceRef === event.instance_ref) : undefined;
    const at = event.ts ? Date.parse(event.ts) : repo.last;
    if (lead && event.ts && (lead.merged > at || lead.workers.some(item =>
      item.kind === 'review' && item.data.verdict && item.end > at))) continue;
    const session_id = event.action === 'turn_failed' || event.action === 'turn_complete' ? event.session_id : null;
    const session = event.action === 'pre_tool_deny' && event.session_ref ? 'host:' + event.session_ref : session_id;
    record({ event, lead, at, session_id }, execution(null, event), null, null, session);
  }

  const groups = new Map();
  for (const { node, result, slice, round, session } of turns) {
    const { worker, lead } = node;
    const { failure, blocked } = result;
    const resolved = worker && (lead.merged || (slice && (worker.run.last_event === 'batch_landed' ||
      worker.data.absorbed === true || round < latest.get(slice))));
    // Only a known session can accumulate hits across turns. Its latest denial links the alert.
    const total = sessions.get(session);
    const count = total ? (total.node === node ? total.count : 0) : result.count;
    const key = slice ?? session ?? node;
    const previous = groups.get(key);
    if (previous?.code === 'SECURITY_DENY') continue;
    if (!resolved && blocked) {
      groups.set(key, { code: 'SECURITY_DENY', reason: blocked, repo, ...node });
    } else if (count >= SECURITY_DENY_THRESHOLD) {
      const reason = '审批拒绝 × ' + count + (!resolved && failure ? ' · ' + failure : '');
      groups.set(key, { code: 'SECURITY_DENY', reason, repo, ...node });
    } else if (!resolved && failure && !previous) {
      groups.set(key, { code: 'HARD_EXEC_FAIL', reason: failure, repo, ...node });
    }
  }
  for (const alert of groups.values()) active.push(alert);
}

export function diagnose(repos) {
  const active = [];
  const closed = [];
  for (const repo of repos) {
    if (repo.corrupt_runs > 0) {
      active.push({ code: 'CONTROL_STATE_INCOMPLETE', reason: '无法读取批次记录 × ' + repo.corrupt_runs,
        repo, at: repo.last });
    }
    const unknown = new Set();
    for (const lead of repo.leads) {
      function add(code, reason, worker, resolved = false) {
        const at = worker?.end ?? worker?.start ?? (lead.last || null);
        (resolved ? closed : active).push({ code, reason, repo, lead, worker, at });
      }
      const leases = lead.leases.filter(l => l.state === 'UNKNOWN');
      for (const lease of leases) {
        const key = sliceKey(lease.run_id, lease.slice_id);
        if (lease.detail === 'DEPENDENCY_WAIT' || unknown.has(key)) continue;
        unknown.add(key);
        const worker = lead.workers.find(w => w.run?.run_id === lease.run_id && w.data.slice_id === lease.slice_id);
        add('LEASE_UNKNOWN', `${key} · 宿主失联，禁止重派`, worker);
      }
      for (const d of lead.delegations) {
        if (d.unknown_child_leases > leases.length) {
          add('LEASE_UNKNOWN', `${d.delegation_id} · 未确认租约 × ${d.unknown_child_leases}，禁止重派`);
        }
        if (!lead.merged && !d.merged_oid && !d.takeover_oid && ['ESCALATED', 'ABORTED'].includes(d.state)) {
          add('UNRESOLVED_BLOCK', `${d.delegation_id} · ${d.state}`);
        }
      }
      const reviews = lead.workers.filter(w => w.kind === 'review' && w.data.verdict)
        .sort((a, b) => b.data.round - a.data.round);
      for (const worker of reviews) {
        const { verdict, intent_aligned } = worker.data;
        if (verdict === 'ISSUES_FOUND' || intent_aligned === false) {
          add('UNRESOLVED_BLOCK', intent_aligned ? 'REVIEW_ISSUES_FOUND' : '意图未对齐', worker,
            !!lead.merged || worker !== reviews[0]);
        }
      }
    }
    executions(repo, unknown, active);
  }
  const recentFirst = (a, b) => b.at - a.at;
  return { active: active.sort(recentFirst), closed: closed.sort(recentFirst) };
}
