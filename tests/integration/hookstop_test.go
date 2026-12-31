package integration

import (
	"bbx-go/assembly/ledger"
	"bbx-go/assembly/runtimehook"
	"encoding/json"
	"os"
	"path/filepath"
	"testing"
)

func TestHookStopUsageAndPlan(t *testing.T) {
	dir := t.TempDir()
	t.Setenv("HOME", dir)
	file := filepath.Join(dir, "transcript.jsonl")
	row := `{"type":"PLANNER_RESPONSE","step_index":0,"created_at":"2026-12-15T01:15:07Z","input_tokens":9}`
	if err := os.WriteFile(file, []byte(row+"\npartial"), 0600); err != nil {
		t.Fatal(err)
	}
	data, err := json.Marshal(map[string]any{"conversationId": "A", "workspace": "demo", "lastUserInput": "/plan", "transcriptPath": file})
	if err != nil {
		t.Fatal(err)
	}
	rt := runtimehook.Runtime{Ledger: ledger.New(filepath.Join(dir, "logs"))}
	for range 2 {
		if err := runtimehook.HandleStop(string(data), rt); err != nil {
			t.Fatal(err)
		}
	}
	stats, err := rt.Ledger.SummarizeRecent("demo", 1)
	if err != nil || stats.TotalEvents != 2 || stats.AnomalyCount != 0 {
		t.Fatalf("stop replay %+v %v", stats, err)
	}
	ok, err := rt.Ledger.HasPreflightEvent("plan_sess_A")
	if !ok || err != nil {
		t.Fatalf("missing session pointer: %v", err)
	}
}
