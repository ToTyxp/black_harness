package worktree_occ

import (
	"reflect"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

func leaseObject(v any) map[string]any {
	row, _ := v.(map[string]any)
	return row
}

func leaseText(v any) string {
	s, _ := v.(string)
	return s
}

func leaseHas(row map[string]any, key string) bool {
	_, found := row[key]
	return found
}

func leaseList(v any) []any {
	rows, _ := v.([]any)
	return rows
}

func leaseScope(v any) []string {
	if list, ok := v.([]string); ok {
		return list
	}
	items := leaseList(v)
	if items == nil {
		return nil
	}
	patterns := make([]string, len(items))
	for i, item := range items {
		value, ok := item.(string)
		if !ok {
			return nil
		}
		patterns[i] = value
	}
	return patterns
}

func leaseFieldEqual(a, b any) bool {
	switch v := a.(type) {
	case string:
		return v != "" && b == v
	case int:
		return b == v
	}
	return false
}

func ticketMatchesLease(request, row map[string]any) bool {
	if !leaseFieldEqual(request["request_id"], row["request_id"]) {
		return false
	}
	receipt := leaseObject(request["receipt"])
	for _, raw := range leaseList(receipt["tickets"]) {
		ticket := leaseObject(raw)
		if !leaseFieldEqual(ticket["lease_id"], row["lease_id"]) {
			continue
		}
		binding := leaseObject(ticket["binding"])
		for _, key := range []string{"request_id", "lease_id", "instance_id", "run_id", "slice_id", "generation", "attempt_id"} {
			if !leaseFieldEqual(row[key], ticket[key]) || !leaseFieldEqual(row[key], binding[key]) {
				return false
			}
		}
		return true
	}
	return false
}

func ownsSlice(run, item, row map[string]any, leaseID, expected string) bool {
	scope := leaseObject(leaseObject(item["spec"])["scope"])
	allowed := leaseScope(scope["allowed"])
	return row != nil && row["lease_id"] == leaseID && row["state"] == expected &&
		leaseFieldEqual(row["instance_id"], run["instance_id"]) && leaseFieldEqual(row["generation"], item["generation"]) &&
		leaseFieldEqual(row["run_id"], run["run_id"]) && leaseFieldEqual(row["slice_id"], item["slice_id"]) &&
		row["branch"] == vocab.ShortBranchName(leaseText(run["target_ref"])) &&
		allowed != nil && reflect.DeepEqual(leaseScope(row["write_scope"]), allowed)
}

func RequireOwner(run, item map[string]any, leaseID, expected string) (map[string]any, error) {
	row := leaseObject(item["lease"])
	verifyTicket := leaseHas(run, "request") && !leaseHas(item, "recovery")
	if !ownsSlice(run, item, row, leaseID, expected) || verifyTicket && !ticketMatchesLease(leaseObject(run["request"]), row) {
		return nil, vocab.NewError("lease", "LEASE_MISMATCH", leaseText(item["slice_id"]))
	}
	return row, nil
}

func UnstartedRecovery(item map[string]any) bool {
	row := leaseObject(item["recovery"])
	if row["state"] != "ESCALATED" || item["host_released"] != true {
		return false
	}
	for _, key := range []string{"pool_instance_id", "thread_id", "turn_id", "candidate_oid", "manifest_sha256"} {
		if value, present := row[key]; !present || value != nil {
			return false
		}
	}
	return true
}

func openLeaseRow(row map[string]any) bool {
	return worktree.LeaseState(leaseText(row["state"])).Open()
}

// PrepareManual preserves the immutable ticket and retires the old checkout
// before any manual Git change can advance the workspace generation.
func PrepareManual(run, item map[string]any) error {
	row := leaseObject(item["lease"])
	if leaseHas(item, "reservation") {
		if row["state"] != "ESCALATED" {
			return vocab.NewError("lease", "LEASE_REQUIRED", leaseText(run["run_id"]))
		}
		if _, err := RequireOwner(run, item, leaseText(row["lease_id"]), "ESCALATED"); err != nil {
			return err
		}
		item["recovery"] = row
		for _, key := range []string{"lease", "reservation", "preflight_reserved", "reserved_effort"} {
			delete(item, key)
		}
	} else if openLeaseRow(row) || leaseHas(run, "request") && !leaseHas(item, "recovery") {
		return vocab.NewError("lease", "LEASE_REQUIRED", leaseText(run["run_id"]))
	}
	generation, present := item["workspace_generation"]
	if !present {
		generation = item["generation"]
	}
	physical := leaseHas(item, "workspace_timing") || item["ready"] != true || present
	if physical && generation != nil {
		item["retired_workspace"] = map[string]any{"generation": generation, "base_sha": item["base_sha"], "head_sha": item["head_sha"]}
		item["workspace_generation"] = nil
	}
	return nil
}

func RequireManualPublication(run map[string]any) error {
	if !leaseHas(run, "request") {
		return nil
	}
	pending, err := PendingLanding(run)
	if err != nil {
		return err
	}
	recovered, open := false, false
	for _, value := range leaseObject(run["slices"]) {
		item := leaseObject(value)
		recovered = recovered || leaseHas(item, "recovery")
		open = open || openLeaseRow(leaseObject(item["lease"]))
	}
	if pending["mode"] == "absorb_group" || !recovered || open {
		return vocab.NewError("lease", "LEASE_REQUIRED", leaseText(run["run_id"]))
	}
	return nil
}
