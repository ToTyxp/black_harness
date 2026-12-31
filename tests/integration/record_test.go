package integration

import (
	"bbx-go/assembly/container"
	"bbx-go/assembly/ledger"
	"testing"
)

func TestRejectionEvidence(t *testing.T) {
	dir := t.TempDir()
	t.Setenv("BBX_LOG_DIR", dir)
	id := container.RecordRejection("BAD_INPUT")
	if id == "" {
		t.Fatal("missing id")
	}
	stats, err := ledger.New(dir).SummarizeRecent("", 10)
	if err != nil || stats.TotalEvents != 1 || stats.AnomalyCount != 1 || len(stats.RecentAnomalies) != 1 {
		t.Fatal(stats, err)
	}
}
