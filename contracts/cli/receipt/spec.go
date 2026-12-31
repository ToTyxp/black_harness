// Package receipt owns full CLI frames and the public MCP projection.
package receipt

import (
	"slices"
	"strings"
)

const (
	MCPOutputLimitBytes    = 1_048_576
	MCPPreviewBytes        = 16_384
	ConsultInlineTextBytes = MCPPreviewBytes
)

// ReceiptSpec describes a command's output family. CLIOnly controls tool
// exposure, not whether the codec can project an existing payload.
type ReceiptSpec struct {
	Family           string
	CLIOnly          bool
	success, failure *rule
}

type rule struct {
	fields          []field
	lease, contract bool
}

type field struct {
	name   string
	nested *rule
	byID   bool
}

func child(name string, nested *rule) field { return field{name: name, nested: nested} }
func byID(name string, nested *rule) field  { return field{name: name, nested: nested, byID: true} }

func keys(names string, children ...field) *rule {
	r := &rule{}
	for _, name := range strings.Fields(names) {
		r.fields = append(r.fields, field{name: name})
	}
	r.fields = append(r.fields, children...)
	return r
}

// Later rules override the value at the original position. In particular,
// failed submit tickets include request, run and generation identities.
func join(rules ...*rule) *rule {
	r := &rule{}
	for _, rule := range rules {
		for _, f := range rule.fields {
			i := slices.IndexFunc(r.fields, func(x field) bool { return x.name == f.name })
			if i < 0 {
				r.fields = append(r.fields, f)
			} else {
				r.fields[i] = f
			}
		}
	}
	return r
}

// ReceiptSpecs returns a fresh table. The command grammar does not own field
// projection, and callers cannot change a later frame's policy.
func ReceiptSpecs() map[string]ReceiptSpec {
	verify := keys("ok exit_code command output_tail reason vacuous matched_repo_paths")
	attribution := keys("failure_class tree_oid failed_cmd contributing_slices",
		child("probe_failure", keys("tree_oid failed_cmd", child("verify", verify))))
	ticket := keys("lease_id slice_id branch instance_id state")
	failedTicket := join(keys("request_id run_id generation"), ticket)
	lease := join(keys("detail pool_instance_id thread_id turn_id"), failedTicket)
	lease.lease = true
	failure := keys("ok phase code error exit_code preflight_event_id evidence_incomplete truncated request_id output overlap_files",
		child("tickets", failedTicket), child("open_child_leases", lease), child("gate_result", verify),
		child("output_error", keys("ok phase code error exit_code")))
	contract := keys("base_ref plan goal gate protect frozen_model max_effort max_attempts max_parallel deadline_ts delegation_id delegation_depth allowed_scope")
	contract.contract = true
	latestReview := keys("round verdict intent_aligned reviewed_sha out_path")
	delegation := keys("delegation_id generation parent_branch child_branch state write_scope frozen_draft_sha merged_oid takeover_oid open_child_leases unknown_child_leases")
	branch := keys("branch target_ref instance_id contract_version coordinator head_sha base_ref base_sha configured plan goal gate protect review_status delegation_id delegation_state frozen_model max_effort max_attempts max_parallel deadline_ts",
		child("open_leases", lease), child("delegations", delegation), child("latest_review", latestReview))
	pool := keys("running reachable stopping active_turns recent_tok_per_sec cache_hit_rate",
		child("live_turns", keys("session_id turn_id step_count elapsed_sec last_tool_kind effort subagent_spawns tok_per_sec")))
	stats := keys("total_events anomaly_count avg_tok_per_sec cache_hit_rate",
		child("recent_anomalies", keys("event_id ts_minute repo_hash component action exit_code duration_ms anomaly_type provider")))
	landing := keys("run_id target_ref current_tip landed_oid mode partial advanced slice_heads shared_paths_merged pending_slices conflicted_slices lease_id lease_ids",
		byID("conflict_diagnostics", keys("ok phase code error reason", child("verify", verify))),
		child("first_failure", keys("slice_id lease_id reason", child("join_verify", verify), child("failure_attribution", attribution))))
	round := keys("ok run_id slice_id round_id state spec_version base_sha expected_head_sha head_sha pinned_oid candidate_round_id staged staged_oid staged_ref resumed_pending_stage worker_state summary reason missing_context_refs lease_id group_lease_ids group_landed_oid session_id preflight_event_id",
		child("local_verify", verify), child("join_verify", verify), child("failure_attribution", attribution),
		child("failure", failure), child("stage_error", failure), child("recovery_error", failure),
		child("turn", keys("ok exit_code session_id assumptions phase reason detail preflight_event_id")))
	slice := keys("slice_id spec_version base_sha head_sha ready generation staged_oid staged_round_id session_id", child("lease", lease), child("rounds", round))
	run := keys("run_id target_ref instance_id contract_version base_sha child_wt goal planned_slices delegation_generation merged_verified_sha",
		byID("slices", slice), child("landed", landing), child("partial_landed", landing), child("branch_contract", contract))
	status := keys("", child("branches", branch), child("ok", nil), child("contract_version", nil), child("run", run),
		child("runs", keys("run_id target_ref branch child_wt base_sha goal state planned_slices total_slices ready_slices staged_slices landed_oid merged_verified_sha")),
		child("total_runs", nil), child("merges", keys("verified_sha target_ref dest_ref main_after merged_at runs")),
		child("total_merges", nil), child("proxy_ok", nil), child("codex_bin", nil), child("detail", nil), child("pool", pool), child("ledger_stats", stats))
	gc := keys("sealed_instances historical_worktrees warnings orphan_ref_buckets")
	for _, kind := range strings.Fields("clones graphs refs branches children directories locks leases archives cows reviews consults probes") {
		gc.fields = append(gc.fields, field{name: kind}, field{name: "removed_" + kind})
	}
	settlement := keys("state lease_id run_id slice_id branch instance_id generation landed_oid group_lease_ids group_landed_oid worker_state summary missing_context_refs")
	leaseFailure := keys("reason detail candidate_oid pool_instance_id thread_id turn_id request_id",
		child("local_verify", verify), child("join_verify", verify), child("failure_attribution", attribution))
	merge := keys("target_ref instance_id main_before main_after verified_sha run_ids dest_ref merge_record parent_instance_id parent_after delegation_id delegation_generation takeover hotspot_advisories",
		child("merged_child", keys("child_ref instance_id verified_sha parent_before parent_after merge_parents")))
	review := keys("verdict intent_aligned round contract_version instance_id reviewed_sha base_ref base_sha diff_stat summary out review_mode skipped_llm gate_only_refresh hotspot_advisories")
	reviewFailure := keys("reason repo_head_sha violations conflict_markers whitespace_warnings whitespace_warning_count whitespace_warnings_truncated detail session_id",
		child("gate_result", verify), child("child_attribution", keys("status", child("candidates", keys("child_ref verified_sha matched_paths match_count")))))
	turn := keys("sandbox repo_head_sha head_drifted session_id out raw_text")
	turnFailure := keys("reason detail partial_out partial_output_bytes idle_for_sec")
	spec := func(family string, fields *rule, extra ...*rule) ReceiptSpec {
		public := join(fields, keys("ok preflight_event_id"))
		failed := append([]*rule{public}, extra...)
		return ReceiptSpec{Family: family, success: public, failure: join(append(failed, failure)...)}
	}
	cliOnly := func(s ReceiptSpec) ReceiptSpec { s.CLIOnly = true; return s }
	return map[string]ReceiptSpec{
		"status":       spec("observe", status),
		"gc":           cliOnly(spec("observe", gc)),
		"branch":       spec("control", keys("branch target_ref child_wt instance_id contract_version coordinator", child("contract", contract))),
		"delegate":     spec("control", keys("delegation_id parent_instance_id child_instance_id parent_branch child_branch parent_contract_version generation state base_sha write_scope protect gate goal lock_header child_wt frozen_draft_sha dirty_paths takeover_oid merged_oid reason", child("open_child_leases", lease))),
		"submit":       spec("control", keys("request_id run_id replayed lease_index_warning job_host_diag_warning", child("tickets", ticket))),
		"abort":        spec("control", join(keys("detail"), settlement), leaseFailure),
		"update-spec":  spec("control", keys("run_id slice_id spec_version missing")),
		"recast":       cliOnly(spec("control", keys("run_id slice_id head_sha archive reason previous_head_sha previous_head_source old_staged_oid old_staged_round_id abandoned_imported_oid"))),
		"wait":         spec("delivery", join(keys("pending timed_out"), settlement), leaseFailure),
		"run":          spec("delivery", round),
		"reverify":     spec("delivery", round),
		"land-batch":   spec("delivery", landing),
		"merge-branch": spec("delivery", merge),
		"merge-main":   spec("delivery", merge),
		"review":       spec("turn", review, reviewFailure),
		"exec":         spec("turn", join(keys("summary"), turn), turnFailure),
		"consult":      spec("turn", join(keys("raw_text_truncated"), turn), turnFailure),
		"lead":         cliOnly(spec("turn", keys("branch instance_id contract_version conversation recipient tier verified_sha report", child("review", latestReview)))),
		"error":        {Family: "error", success: failure, failure: failure},
	}
}
