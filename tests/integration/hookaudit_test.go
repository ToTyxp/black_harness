package integration

import (
	"bbx-go/assembly/container"
	"bbx-go/assembly/ledger"
	"bbx-go/contracts/ports/guard"
	"strings"
	"testing"
)

func TestHookAuditEvidence(t *testing.T) {
	log := ledger.New(t.TempDir())
	req := guard.HostToolRequest{ToolName: "inspect", Workspace: "repo", Args: map[string]any{"secret": "private"}}
	reason, err := container.RecordHookVerdict(log, req, guard.GuardVerdict{Action: "deny", Reason: "blocked", Rule: "rule"}, "agy", "default")
	if err != nil || reason != "[rule] blocked" {
		t.Fatalf("reason %q %v", reason, err)
	}
	stats, err := log.SummarizeRecent("repo", 1)
	if err != nil || stats.AnomalyCount != 1 || len(stats.RecentAnomalies) != 1 || stats.RecentAnomalies[0]["action"] != "pre_tool_deny" {
		t.Fatalf("audit %+v %v", stats, err)
	}
	key := container.MergeReceiptKey("project", "test", strings.Repeat("AB", 20))
	if key != "merge_cli_b87410498b26d0a7afbe1d9ad394ae507ee10771687f2b231b4d20269682604d" {
		t.Fatalf("wrong key %s", key)
	}
}
