package worktree_occ

import (
	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

func invalidReceipt(detail string) error {
	return vocab.NewError("submit", "INVALID_JOB_RECEIPT", detail)
}

// staticReceipt authenticates the immutable request without requiring a live
// run. Replayed tickets can be inspected but cannot authorize another launch.
func staticReceipt(request map[string]any, requestID, target string) (worktree.SubmitResult, error) {
	row := leaseObject(request["receipt"])
	// Only omission selects the contract default. An explicit null must
	// not inherit true through the standard decoder's null handling.
	result := worktree.SubmitResult{OK: !leaseHas(row, "ok")}
	if leaseHas(row, "replayed") || leaseHas(row, "lease_index_warning") || DecodeRecord(row, &result) != nil {
		return worktree.SubmitResult{}, invalidReceipt("")
	}
	result.Replayed = true
	if result.Validate() != nil || request["request_id"] != requestID || result.RequestID != requestID {
		return worktree.SubmitResult{}, invalidReceipt("")
	}
	for _, ticket := range result.Tickets {
		if ticket.Branch != vocab.ShortBranchName(target) {
			return worktree.SubmitResult{}, invalidReceipt("")
		}
	}
	return result, nil
}

func replayReceipt(run map[string]any, requestID string) (worktree.SubmitResult, error) {
	result, err := staticReceipt(leaseObject(run["request"]), requestID, leaseText(run["target_ref"]))
	if err != nil {
		return worktree.SubmitResult{}, err
	}
	sids := leaseScope(run["planned_slices"])
	if result.RunID != run["run_id"] || len(sids) != len(result.Tickets) {
		return worktree.SubmitResult{}, invalidReceipt("")
	}
	for i, ticket := range result.Tickets {
		if ticket.SliceID != sids[i] || ticket.InstanceID != run["instance_id"] {
			return worktree.SubmitResult{}, invalidReceipt("")
		}
	}
	return result, nil
}
