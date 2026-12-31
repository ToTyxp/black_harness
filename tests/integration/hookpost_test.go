package integration

import (
	"bbx-go/assembly/ledger"
	"bbx-go/assembly/runtimehook"
	"encoding/json"
	"testing"
)

func TestHookPostFailureDeduplication(t *testing.T) {
	t.Setenv("HOME", t.TempDir())
	rt := runtimehook.Runtime{Ledger: ledger.New(t.TempDir())}
	success := `{"ok":true,"preflight_event_id":"p"}`
	failure := `{"ok":false,"exit_code":19,"truncated":true,"preflight_event_id":"p"}`
	for _, body := range []string{success, failure, failure} {
		raw, err := json.Marshal(map[string]any{"toolCall": map[string]any{"name": "bbx_exec", "args": map[string]any{"repo": "demo"}}, "toolResult": body})
		if err != nil {
			t.Fatal(err)
		}
		if err := runtimehook.HandlePostToolUse(string(raw), rt); err != nil {
			t.Fatal(err)
		}
	}
	s, err := rt.Ledger.SummarizeRecent("", 2)
	if err != nil || s.TotalEvents != 2 || s.AnomalyCount != 1 || len(s.RecentAnomalies) != 1 || s.RecentAnomalies[0]["exit_code"] != 19 {
		t.Fatalf("post deduplication %+v %v", s, err)
	}
	for _, key := range []string{"p", "post_error_p"} {
		if ok, err := rt.Ledger.HasPreflightEvent(key); err != nil || !ok {
			t.Errorf("missing %q %v", key, err)
		}
	}
}
