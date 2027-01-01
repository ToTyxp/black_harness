package fact_ledger

import (
	"bytes"
	"encoding/hex"
	"encoding/json"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"strings"
	"testing"

	"bbx-go/contracts/ports/ledger"
	"bbx-go/contracts/primitives/jsonstrict"
)

func TestAGYMeterContract(t *testing.T) {
	for i, raw := range readLedgerFixture(t, "agymeter") {
		c := raw.(map[string]any)
		dir := t.TempDir()
		path := filepath.Join(dir, "transcript.jsonl")
		var transcript bytes.Buffer
		for _, row := range c["rows"].([]any) {
			if err := json.NewEncoder(&transcript).Encode(row); err != nil {
				t.Fatal(err)
			}
		}
		tail, err := hex.DecodeString(c["tail"].(string))
		if err != nil {
			t.Fatal(err)
		}
		transcript.Write(tail)
		if err := os.WriteFile(path, transcript.Bytes(), 0640); err != nil {
			t.Fatal(err)
		}
		before, err := os.Stat(path)
		if err != nil {
			t.Fatal(err)
		}
		events := []any{}
		counts := []any{}
		message := ""
		for event, err := range IterAGYEvents(path, c["session"].(string), "demo", func(n int) { counts = append(counts, n) }) {
			if err != nil {
				message = err.Error()
				break
			}
			if event.TranscriptPath != path {
				t.Fatalf("unexpected transcript path %q", event.TranscriptPath)
			}
			event.TranscriptPath = filepath.Base(path)
			data, err := json.Marshal(event)
			if err != nil {
				t.Fatal(err)
			}
			value, err := jsonstrict.Decode(data)
			if err != nil {
				t.Fatal(err)
			}
			events = append(events, value)
		}
		expected, _ := c["error"].(string)
		if message != expected || !reflect.DeepEqual(counts, c["corrupt"]) || (message == "" && !reflect.DeepEqual(events, c["events"])) {
			t.Errorf("case %d events %#v corrupt %v err %q want %#v", i, events, counts, message, c)
		}
		after, err := os.Stat(path)
		if err != nil || after.Mode() != before.Mode() || after.ModTime() != before.ModTime() {
			t.Fatalf("read changed transcript metadata: %v", err)
		}
		data, err := os.ReadFile(path)
		if err != nil || !bytes.Equal(data, transcript.Bytes()) {
			t.Fatal("read changed transcript")
		}
	}
}

func TestRejectedTranscripts(t *testing.T) {
	dir := t.TempDir()
	name := filepath.Join(dir, "transcript")
	if err := os.WriteFile(name, []byte("a"), 0644); err != nil {
		t.Fatal(err)
	}
	must(t, os.Chmod(name, 0644))
	requireLedgerMode(t, name, 0644)
	root, err := os.OpenRoot(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer root.Close()
	file, err := os.Open(name)
	if err != nil {
		t.Fatal(err)
	}
	if err := checkRegular(root, "transcript", file, true); err != nil {
		t.Fatal(err)
	}
	file.Close()
	requireLedgerMode(t, name, 0600)
	if err := checkRegular(root, "transcript", file, false); err == nil {
		t.Fatal("closed file accepted")
	}
	readErr := false
	readPlannerEvents(file, name, "A", "", nil, func(e ledger.FactEventInput, err error) bool { readErr = err != nil; return true })
	if !readErr {
		t.Fatal("read failure ignored")
	}
	if err := os.Symlink(name, name+".link"); err != nil {
		t.Fatal(err)
	}
	if err := os.Link(name, name+".hard"); err != nil {
		t.Fatal(err)
	}
	for _, path := range []string{name, name + ".link", name + ".absent", filepath.Join(dir, "missing", "transcript")} {
		seen := false
		for _, err := range IterAGYEvents(path, "A", "", nil) {
			seen = err != nil
		}
		if !seen {
			t.Errorf("unexpectedly accepted %s", path)
		}
	}
}

func TestReadLegacyPathsAndTail(t *testing.T) {
	data := `{"local_only":{"workspace":"a\udcFFb","repo":"\ud83d\ude42","transcript_path":"\\udcff"}}
{"local_only":{"workspace":"a\udcff"},"bad":"\udc80"}
{"local_only":{"workspace":"\udcFF"},}
{"event_id":"b"}
{"partial":`
	var seen []int64
	corrupt := 0
	err := readRecords(strings.NewReader(data), func(n int) { corrupt = n }, func(record map[string]any, n int64) bool {
		seen = append(seen, n)
		if local, ok := record["local_only"].(map[string]any); ok {
			want := map[string]any{"workspace": map[string]any{"fs_bytes_hex": "61ff62"}, "repo": "🙂", "transcript_path": `\udcff`}
			if !reflect.DeepEqual(local, want) {
				t.Fatalf("legacy paths %#v", local)
			}
		}
		return true
	})
	if err != nil || corrupt != 2 || !slices.Equal(seen, []int64{int64(strings.IndexByte(data, '\n') + 1), int64(strings.LastIndexByte(data, '\n') + 1)}) {
		t.Fatalf("offsets %v corrupt %d error %v", seen, corrupt, err)
	}
	seen = nil
	err = readRecords(strings.NewReader(data), nil, func(_ map[string]any, n int64) bool { seen = append(seen, n); return false })
	if err != nil || len(seen) != 1 {
		t.Fatal("visitor did not stop")
	}
}

func TestPlannerTime(t *testing.T) {
	if !plannerTime("2026-12-23 12:34:47") || plannerTime("0000-01-01") || plannerTime("2026-02-29") {
		t.Fatal("unexpected planner timestamp validation")
	}
}

func TestRefuseRelativeTranscriptSymlink(t *testing.T) {
	dir := t.TempDir()
	real := filepath.Join(dir, "original")
	if err := os.WriteFile(real, nil, 0600); err != nil {
		t.Fatal(err)
	}
	link := filepath.Join(dir, "linked")
	if err := os.Symlink("original", link); err != nil {
		t.Fatal(err)
	}
	var blocked bool
	for _, err := range IterAGYEvents(link, "test", "", nil) {
		blocked = err != nil
	}
	if !blocked {
		t.Fatal("relative symlink was accepted")
	}
}

func TestAGYMeterHandoff(t *testing.T) {
	path := filepath.Join(t.TempDir(), "transcript.jsonl")
	mustWrite := os.WriteFile(path, []byte(`{"type":"PLANNER_RESPONSE","created_at":"2026-01-02T12:34:56+0800","step_index":0,"input_tokens":101,"cache_read_tokens":73,"output_tokens":9,"content":"private"}`+"\n"), 0600)
	if mustWrite != nil {
		t.Fatal(mustWrite)
	}
	events := 0
	for event, err := range IterAGYEvents(path, "session-A", "demo", nil) {
		if err != nil {
			t.Fatal(err)
		}
		events++
		projected := ToOutboundAllowlistRecord(map[string]any{"component": event.Component, "action": event.Action, "provider": *event.Provider, "metrics": event.Metrics})
		want := map[string]any{"input_tokens": 101, "cached_input_tokens": 73, "output_tokens": 9, "reasoning_tokens": nil, "response_duration_ms": nil}
		if !reflect.DeepEqual(projected["metrics"], want) || projected["action"] != "agy_response" || projected["provider"] != "agy" {
			t.Fatalf("invalid projected planner event %#v", projected)
		}
	}
	if events != 1 {
		t.Fatalf("expected one response, got %d", events)
	}
}
