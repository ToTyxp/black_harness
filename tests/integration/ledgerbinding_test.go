package integration

import (
	"bytes"
	"os"
	"path/filepath"
	"testing"

	binding "bbx-go/assembly/ledger"
	"bbx-go/contracts/ports/ledger"
	"bbx-go/contracts/primitives/jsonstrict"
)

func TestLedgerBindingPersistence(t *testing.T) {
	root := t.TempDir()
	e := ledger.NewFactEventInput("worktree_occ", "delegate_abort", 1)
	e.Workspace = "private workspace"
	e.RawDiag = "private diagnostics"
	e.IsAnomaly = true
	key := "private reservation"
	e.IdempotencyKey = &key
	ids, err := binding.New(root).AppendEvents([]ledger.FactEventInput{e, e})
	if err != nil || len(ids) != 2 || ids[0] == "" || ids[0] != ids[1] {
		t.Fatalf("receipts %v, %v", ids, err)
	}
	daily, err := filepath.Glob(filepath.Join(root, "events", "*.jsonl"))
	if err != nil || len(daily) != 1 {
		t.Fatalf("daily files %v, %v", daily, err)
	}
	data, err := os.ReadFile(daily[0])
	if err != nil || bytes.Count(data, []byte{'\n'}) != 1 || bytes.Contains(data, []byte("private")) {
		t.Fatalf("journal must contain one redacted record: %v", err)
	}
	record, err := jsonstrict.Decode(data)
	if err != nil || record.(map[string]any)["event_id"] != string(ids[0]) {
		t.Fatalf("journal receipt %v, %v", record, err)
	}
	stats, err := binding.New(root).SummarizeRecent(e.Workspace, 1)
	if err != nil || stats.TotalEvents != 1 || stats.AnomalyCount != 1 || len(stats.RecentAnomalies) != 1 || stats.RecentAnomalies[0]["event_id"] != string(ids[0]) {
		t.Fatalf("reopened summary %#v, %v", stats, err)
	}
}
