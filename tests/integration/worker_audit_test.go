package integration

import (
	"testing"

	"bbx-go/assembly/container"
	"bbx-go/assembly/ledger"
)

func TestWorkerDeniedEvidence(t *testing.T) {
	log := ledger.New(t.TempDir())
	result := map[string]any{
		"ok": false, "lease_id": "lease", "dispatch_kind": "worker",
		"turn":    map[string]any{"ok": true, "session_id": "session"},
		"failure": map[string]any{"phase": "audit", "code": "GIT_FENCE_DENY", "error": "private path"},
	}
	container.RecordRepoRegistration(log, "/project")
	container.RecordWorkerAudit(log, "/project", result)
	result["dispatch_kind"] = "reverify"
	container.RecordWorkerAudit(log, "/project", result)
	summary, err := log.SummarizeRecent("/project", 4)
	if err != nil || summary.TotalEvents != 2 || summary.AnomalyCount != 1 || len(summary.RecentAnomalies) != 1 {
		t.Fatalf("ledger output: %+v %v", summary, err)
	}
	if row := summary.RecentAnomalies[0]; row["action"] != "verify_failed" || row["anomaly_type"] != "GIT_FENCE_DENY" {
		t.Fatalf("audit identity: %v", row)
	}
}
