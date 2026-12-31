package container

import "bbx-go/contracts/ports/ledger"

// RecordRepoRegistration keeps the local repository discoverable independently
// of delegation events, which retain only a workspace hash.
func RecordRepoRegistration(log ledger.FactLedgerPort, repo string) {
	event := ledger.NewFactEventInput("bbx_cli", "other_tool", 0)
	event.Repo, event.Workspace = repo, repo
	SafeAppendEvent(log, event)
}

func workerAuditDenied(result, turn, failure map[string]any, lease string) bool {
	return result["dispatch_kind"] == "worker" && result["ok"] == false &&
		turn["ok"] == true && failure["phase"] == "audit" && failure["code"] == "GIT_FENCE_DENY" && lease != ""
}

// RecordWorkerAudit binds a denied worker change to its lease. Reverification,
// merge failures and the private path diagnostic do not belong to this event.
func RecordWorkerAudit(log ledger.FactLedgerPort, repo string, result map[string]any) {
	turn, _ := result["turn"].(map[string]any)
	failure, _ := result["failure"].(map[string]any)
	lease, _ := result["lease_id"].(string)
	if !workerAuditDenied(result, turn, failure, lease) {
		return
	}
	event := ledger.NewFactEventInput("worktree_occ", "verify_failed", 1)
	event.IsAnomaly, event.AnomalyType = true, "GIT_FENCE_DENY"
	event.Repo, event.Workspace, event.CorrelationID = repo, repo, &lease
	event.Metrics = map[string]any{"lease_id": lease, "session_id": turn["session_id"]}
	SafeAppendEvent(log, event)
}
