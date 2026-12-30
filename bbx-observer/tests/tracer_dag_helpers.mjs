import { CanonicalFact } from "../projection.mjs";
import { correlateFacts } from "../correlator.mjs";
import { reduceTraceGraphs } from "../reducer.mjs";

export const repo = "/repo";
export const ts = n => new Date(Date.UTC(2026, 0, 1, 0, 0, n)).toISOString();
export const fact = (kind, fact_id, payload, n = 1, path = repo) =>
  CanonicalFact({ kind, fact_id, payload, ts: ts(n), repo: path, source: "test" });
export const instance = (id = "i", extra = {}) =>
  fact("occ_instance", id, { instance_id: id, target_ref: "refs/heads/feat/" + id, created_at: ts(0), ...extra });
export const run = (id, slices, extra = {}) =>
  fact("occ_run", id, { run_id: id, instance_id: "i", slices, ...extra });
export const turn = (id, extra, n = 1, path = repo) =>
  fact("ledger_turn", id, {
    event_id: id, action: "turn_complete", provider: "codex",
    policy_id: "guard:rpc_roles.exec.readonly", session_id: "session", turn_id: id, ...extra,
  }, n, path);
export const link = facts => correlateFacts({ repo, facts });
export const graphs = facts => reduceTraceGraphs(link(facts));
export const local = { rounds: [{ dispatch_kind: "reverify", pinned_oid: "pin", verify: { ok: true, exec_ms: 2 } }] };
export const review = (round, n, sha, verdict = "PASS") => ({
  round, verdict, reviewed_sha: sha, intent_aligned: true,
  started_at: ts(n), ended_at: ts(n + 1), out_path: `/r${round}.json`,
});
export function replayOf(facts, counts) {
  const linked = link(facts);
  return {
    facts, linked,
    snapshot: {
      traces: reduceTraceGraphs(linked), raw_counts: counts, accounted_counts: counts,
      orphan_facts: linked.orphan_facts,
    },
  };
}
