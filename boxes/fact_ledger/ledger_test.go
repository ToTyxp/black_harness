package fact_ledger

import (
	"bytes"
	"encoding/hex"
	"encoding/json"
	"errors"
	"math"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"bbx-go/contracts/ports/ledger"
	"bbx-go/contracts/primitives/jsonstrict"
	"bbx-go/vocab"
)

func must(t *testing.T, err error) {
	t.Helper()
	if err != nil {
		t.Fatal(err)
	}
}
func reject(t *testing.T, err error) {
	t.Helper()
	if err == nil {
		t.Fatal("operation unexpectedly succeeded")
	}
}

func mustRoot(t *testing.T, path string) *os.Root {
	t.Helper()
	d, err := os.OpenRoot(path)
	must(t, err)
	t.Cleanup(func() { d.Close() })
	return d
}

func mustRead(t *testing.T, path string) []byte {
	t.Helper()
	b, err := os.ReadFile(path)
	must(t, err)
	return b
}

func text(s string) *string { return &s }
func today() string         { return time.Now().UTC().Format(time.DateOnly) + ".jsonl" }

func eventWithKey(key string) ledger.FactEventInput {
	e := ledger.NewFactEventInput("codex_runner", "turn_preflight", 0)
	e.IdempotencyKey = &key
	return e
}

func TestFactLedgerContract(t *testing.T) {
	for i, raw := range readLedgerFixture(t, "factledger") {
		c := raw.(map[string]any)
		dir := t.TempDir()
		l := NewFactLedger(dir)
		events := []ledger.FactEventInput{}
		for _, value := range c["events"].([]any) {
			entry := value.(map[string]any)
			data, err := json.Marshal(entry)
			must(t, err)
			var event ledger.FactEventInput
			must(t, json.Unmarshal(data, &event))
			event.Metrics, _ = entry["metrics"].(map[string]any)
			events = append(events, event)
		}
		ids, err := l.AppendEvents(events)
		if code, ok := c["error"]; ok {
			var failure *vocab.BbxError
			if !errors.As(err, &failure) || failure.Phase != "ledger" || failure.Code != code {
				t.Fatalf("case %d wrong failure %v", i, err)
			}
			continue
		}
		must(t, err)
		receipts := []any{}
		for _, id := range ids {
			if !eventPattern.MatchString(string(id)) {
				t.Fatalf("invalid id %q", id)
			}
			receipts = append(receipts, slices.Index(ids, id))
		}
		if !reflect.DeepEqual(receipts, c["receipts"]) {
			t.Errorf("case %d receipts %v want %v", i, receipts, c["receipts"])
		}
		l = NewFactLedger(dir)
		for ref, want := range c["references"].(map[string]any) {
			found, err := l.HasPreflightEvent(ref)
			must(t, err)
			if found != want {
				t.Errorf("case %d ref %s got %v want %v", i, ref, found, want)
			}
		}
		summary, err := l.SummarizeRecent("", ledger.DefaultSummaryLimit)
		must(t, err)
		for _, r := range summary.RecentAnomalies {
			r["event_id"] = slices.Index(ids, vocab.EventID(r["event_id"].(string)))
			if !minutePattern.MatchString(r["ts_minute"].(string)) {
				t.Fatal("invalid timestamp")
			}
			delete(r, "ts_minute")
		}
		generated, err := json.Marshal(summary)
		must(t, err)
		got, err := jsonstrict.Decode(generated)
		must(t, err)
		if !reflect.DeepEqual(got, c["stats"]) {
			t.Errorf("case %d got %v want %v", i, got, c["stats"])
		}

	}
}

func TestLedgerWorkspaceAndDelegation(t *testing.T) {
	dir := t.TempDir()
	l := NewFactLedger(dir)
	workspace := "/demo/bad-\xff"
	e := ledger.NewFactEventInput("codex_runner", "turn_failed", 1)
	e.Workspace = workspace
	e.Repo = "/repo"
	e.TranscriptPath = "/transcript-\x80"
	e.IsAnomaly = true
	e.Provider = text("codex")
	e.MergeTelemetry = map[string]any{"raw": "secret"}
	e.Metrics = map[string]any{"tok_per_sec": 2, "cache_hit_rate": 0.75}
	other := e
	other.Workspace = hex.EncodeToString([]byte(workspace))
	delegate := e
	delegate.Action = "delegate_abort"
	delegate.IdempotencyKey = text("private-key")
	delegate.PreflightEventID = text("private-ref")
	delegate.Repo = ""
	delegate.RawDiag = "private diagnostics"
	ids, err := l.AppendEvents([]ledger.FactEventInput{e, other, delegate})
	must(t, err)
	replayed, err := l.AppendEvent(delegate)
	must(t, err)
	if replayed != ids[2] {
		t.Fatal("delegation receipt changed")
	}
	for _, tc := range []struct {
		scope string
		total int
	}{{workspace, 2}, {other.Workspace, 1}, {"", 3}, {"unknown", 0}} {
		stats, err := l.SummarizeRecent(tc.scope, 1)
		must(t, err)
		if stats.TotalEvents != tc.total || stats.AnomalyCount != tc.total || len(stats.RecentAnomalies) != min(1, tc.total) {
			t.Fatalf("scope %s: %#v", tc.scope, stats)
		}
		if tc.scope == workspace && stats.RecentAnomalies[0]["event_id"] != string(ids[2]) {
			t.Fatal("anomalies out of order")
		}
	}
	stats, err := l.SummarizeRecent("", -1)
	must(t, err)
	if len(stats.RecentAnomalies) != 0 || stats.AnomalyCount != 3 {
		t.Fatal("negative limit changed totals")
	}
	data := mustRead(t, filepath.Join(dir, eventsName, today()))
	if bytes.Contains(data, []byte("private")) || !bytes.Contains(data, []byte("fs_bytes_hex")) || !bytes.Contains(data, []byte("workspace_hash")) {
		t.Fatalf("unexpected data %s", data)
	}
	got, err := jsonstrict.Decode(bytes.Split(data, []byte{'\n'})[2])
	must(t, err)
	if got.(map[string]any)["merge_telemetry"] != nil {
		t.Fatal("delegated metadata escaped")
	}
}

func TestLedgerConcurrencyAndTornTail(t *testing.T) {
	dir := t.TempDir()
	l := NewFactLedger(dir)
	first, err := l.AppendEvent(eventWithKey("one"))
	must(t, err)
	day := filepath.Join(dir, eventsName, today())
	file, err := os.OpenFile(day, os.O_WRONLY|os.O_APPEND, 0)
	must(t, err)
	_, err = file.WriteString(strings.Repeat("x", 70000))
	must(t, err)
	must(t, file.Close())
	replayed, err := l.AppendEvent(eventWithKey("one"))
	must(t, err)
	if replayed != first {
		t.Fatal("incomplete tail affected replay")
	}
	var wg sync.WaitGroup
	var ids [4]vocab.EventID
	for i := range ids {
		wg.Add(1)
		go func() {
			defer wg.Done()
			id, err := NewFactLedger(dir).AppendEvent(eventWithKey("two"))
			if err != nil {
				t.Errorf("append %d: %v", i, err)
			}
			ids[i] = id
		}()
	}
	wg.Wait()
	for _, id := range ids {
		if id == first || id == "" || id != ids[0] {
			t.Fatalf("duplicate or missing receipt %v", ids)
		}
	}
	data := mustRead(t, day)
	if bytes.Count(data, []byte{'\n'}) != 2 || bytes.Contains(data, []byte("xxxx")) {
		t.Fatal("partial suffix not removed")
	}
	for _, id := range []vocab.EventID{first, ids[0]} {
		ok, err := l.HasPreflightEvent(string(id))
		must(t, err)
		if !ok {
			t.Fatalf("missing ID %s", id)
		}
	}
	if ok, err := l.HasPreflightEvent(""); ok || err != nil {
		t.Fatal("empty reference matched")
	}
	missing := string(first)[:13] + "000000000000"
	if ok, err := l.HasPreflightEvent(missing); ok || err != nil {
		t.Fatal("unknown ID matched")
	}
}

func TestLedgerRejectsInvalidBatch(t *testing.T) {
	dir := t.TempDir()
	l := NewFactLedger(dir)
	e := ledger.NewFactEventInput("runtime_hook", "probe", 0)
	e.Metrics = map[string]any{"bad": math.NaN()}
	_, err := l.AppendEvent(e)
	reject(t, err)
	var b *vocab.BbxError
	if errors.As(err, &b) {
		t.Fatal("unkeyed error converted")
	}
	_, err = l.AppendEvents([]ledger.FactEventInput{eventWithKey("valid"), eventWithKey(" ")})
	reject(t, err)
	entries, err := os.ReadDir(filepath.Join(dir, eventsName))
	must(t, err)
	if len(entries) != 0 {
		t.Fatal("appended invalid batch")
	}
	must(t, os.WriteFile(filepath.Join(dir, eventsName, today()), []byte("{\"idempotency_key\":\"bad\"}\n"), 0600))
	_, err = l.AppendEvent(eventWithKey("bad"))
	if !errors.As(err, &b) || b.Code != "LEDGER_WRITE_FAILED" {
		t.Fatalf("missing event ID: %v", err)
	}
}

func TestFactLedgerPortHandoff(t *testing.T) {
	root := t.TempDir()
	path := filepath.Join(root, "agy.jsonl")
	row := `{"type":"PLANNER_RESPONSE","created_at":"2026-01-02T12:34:56Z","step_index":1,"input_tokens":41,"content":"private prompt"}`
	must(t, os.WriteFile(path, []byte(row+"\n"), 0600))
	logs := filepath.Join(root, "logs")
	appendSession := func(session string) vocab.EventID {
		var port ledger.FactLedgerPort = NewFactLedger(logs)
		var id vocab.EventID
		for event, err := range IterAGYEvents(path, session, "demo", nil) {
			must(t, err)
			id, err = port.AppendEvent(event)
			must(t, err)
		}
		if id == "" {
			t.Fatal("missing planner event")
		}
		return id
	}
	first := appendSession("A")
	day := filepath.Join(logs, eventsName, today())
	before := mustRead(t, day)
	if appendSession("A") != first || !bytes.Equal(before, mustRead(t, day)) {
		t.Fatal("replay duplicated event")
	}
	if appendSession("B") == first {
		t.Fatal("distinct sessions share receipt")
	}
	stats, err := NewFactLedger(logs).SummarizeRecent("demo", 0)
	must(t, err)
	if stats.TotalEvents != 2 || stats.AnomalyCount != 0 || bytes.Contains(mustRead(t, day), []byte("private prompt")) {
		t.Fatalf("invalid journal %v", stats)
	}
}
