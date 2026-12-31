package runtimehook

import (
	"bbx-go/contracts/ports/ledger"
	"bbx-go/contracts/primitives/jsonstrict"
	"bbx-go/vocab"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
)

type stopLog struct {
	hookRecorder
	batch    []ledger.FactEventInput
	batchErr error
}

func (l *stopLog) AppendEvents(events []ledger.FactEventInput) ([]vocab.EventID, error) {
	l.batch = events
	if l.batchErr != nil {
		return nil, l.batchErr
	}
	return []vocab.EventID{"id"}, nil
}

func TestStopContract(t *testing.T) {
	home := t.TempDir()
	t.Setenv("HOME", home)
	data, err := os.ReadFile("../../tests/fixtures/hookstop.json")
	if err != nil {
		t.Fatal(err)
	}
	value, err := jsonstrict.Decode([]byte(strings.ReplaceAll(string(data), "$ROOT", home)))
	if err != nil {
		t.Fatal(err)
	}
	fixture := value.(map[string]any)
	row, err := json.Marshal(fixture["row"])
	if err != nil {
		t.Fatal(err)
	}
	for name, tail := range map[string]string{"transcript.jsonl": "\nbad\ntail", "transcript_full.jsonl": "\n"} {
		if err := os.WriteFile(filepath.Join(home, name), []byte(string(row)+tail), 0600); err != nil {
			t.Fatal(err)
		}
	}
	cases := fixture["cases"].([]any)
	if len(cases) == 0 {
		t.Fatal("missing stop cases")
	}
	for i, entry := range cases {
		c := entry.(map[string]any)
		l := &stopLog{batch: []ledger.FactEventInput{}, hookRecorder: hookRecorder{events: []ledger.FactEventInput{}}}
		raw, err := json.Marshal(c["payload"])
		if err != nil {
			t.Fatal(err)
		}
		err = HandleStop(string(raw), Runtime{Ledger: l})
		msg := ""
		if err != nil {
			msg = err.Error()
		}
		want, _ := c["error"].(string)
		if msg != want || !reflect.DeepEqual(wireValue(t, l.events), c["events"]) || !reflect.DeepEqual(wireValue(t, l.batch), c["batch"]) {
			t.Errorf("case %d message %q, events %#v, batch %#v, want %#v", i, msg, l.events, l.batch, c)
		}
	}
	l := &stopLog{batchErr: errors.New("write error")}
	err = HandleStop(`{"conversationId":"A","transcriptPath":"`+filepath.Join(home, "transcript_full.jsonl")+`"}`, Runtime{Ledger: l})
	if err != nil || len(l.events) != 1 || l.events[0].RawDiag != "agy_meter batch append failed" {
		t.Fatalf("warning %+v %v", l.events, err)
	}
	if err := HandleStop("{bad", Runtime{}); err != nil {
		t.Fatal(err)
	}
}

func TestArtifactSelection(t *testing.T) {
	dir := t.TempDir()
	for _, name := range []string{"task.md", "Walkthrough.MD", "note.txt"} {
		if err := os.WriteFile(filepath.Join(dir, name), nil, 0600); err != nil {
			t.Fatal(err)
		}
	}
	if err := os.Symlink("note.txt", filepath.Join(dir, "plan.md")); err != nil {
		t.Fatal(err)
	}
	if hasPlanArtifact(dir) || artifactDir(nil, "", "") != "" {
		t.Fatal("false plan")
	}
	if err := os.WriteFile(filepath.Join(dir, "Design.MD"), nil, 0600); err != nil {
		t.Fatal(err)
	}
	if !hasPlanArtifact(dir) {
		t.Fatal("plan missing")
	}
	if meterError(os.ErrPermission) != "PermissionError" || meterError(errors.New("invalid transcript")) != "OSError" {
		t.Fatal("incorrect transcript error")
	}
}

func TestUnreadableArtifactDirectory(t *testing.T) {
	dir := t.TempDir()
	if err := os.Chmod(dir, 0); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		if err := os.Chmod(dir, 0700); err != nil {
			t.Error(err)
		}
	})
	if hasPlanArtifact(dir) {
		t.Fatal("unreadable directory classified as a plan")
	}
}
