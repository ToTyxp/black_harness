package fact_ledger

import (
	"bytes"
	"errors"
	"os"
	"path/filepath"
	"testing"

	"bbx-go/contracts/ports/ledger"
	"bbx-go/vocab"
)

func TestIndependentReceiptDomains(t *testing.T) {
	root := t.TempDir()
	events := filepath.Join(root, eventsName)
	must(t, os.Mkdir(events, 0700))
	for day, id := range map[string]string{"2000-01-01.jsonl": "earliest", "2000-01-02.jsonl": "latest"} {
		data := "{}\n" + `{"event_id":"` + id + `","preflight_event_id":"shared","idempotency_key":"shared"}` + "\n" +
			`{"event_id":"` + id + `","preflight_event_id":"merge_cli_x"}` + "\n" +
			`{"event_id":"other","idempotency_key":"merge_cli_x"}` + "\n"
		must(t, os.WriteFile(filepath.Join(events, day), []byte(data), 0600))
	}
	ref := ledger.NewFactEventInput("runtime_hook", "probe", 0)
	ref.PreflightEventID = text("shared")
	l := NewFactLedger(root)
	ids, err := l.AppendEvents([]ledger.FactEventInput{ref, eventWithKey("shared"), eventWithKey("merge_cli_x"), ref})
	must(t, err)
	if ids[0] != "earliest" || ids[1] != "latest" || ids[2] != "earliest" || ids[3] != "earliest" {
		t.Fatalf("domain precedence %v", ids)
	}
	dir := mustRoot(t, events)
	first := loadDay(dir, "2000-01-01.jsonl")
	if first == nil || first.keys["merge_cli_x"] != "earliest" || first.refs["merge_cli_x"] != "earliest" {
		t.Fatal("split synthetic receipt")
	}
}

func TestDiscardInvalidSnapshots(t *testing.T) {
	dir := mustRoot(t, t.TempDir())
	name := today()
	d := emptyDay()
	for field, invalid := range map[string]any{
		"version": 1, "offset": -1, "size": "0", "keys": []any{}, "refs": map[string]string{"scope": ""}, "anchor": false,
	} {
		fields := d.fields()
		fields[field] = invalid
		payload, err := encodeRecord(fields)
		must(t, err)
		must(t, dir.WriteFile(snapshotName(name), append([]byte(digest(payload)+"\n"), payload...), 0600))
		if loadDay(dir, name) != nil {
			t.Fatalf("accepted invalid %s", field)
		}
	}
	d.keys["post_error_conflict"] = "first"
	d.refs["post_error_conflict"] = "second"
	must(t, saveDay(dir, name, d))
	if loadDay(dir, name) != nil {
		t.Fatal("accepted split receipt")
	}
	d.keys["invalid"] = "\xff"
	reject(t, saveDay(dir, name, d))
}

func TestRecoverAfterIndexPublicationFailure(t *testing.T) {
	logs := t.TempDir()
	events := filepath.Join(logs, eventsName)
	snapshot := filepath.Join(events, snapshotName(today()))
	must(t, os.MkdirAll(snapshot, 0700))
	l := NewFactLedger(logs)
	batch := []ledger.FactEventInput{eventWithKey("a"), eventWithKey("b")}
	_, err := l.AppendEvents(batch)
	var failed *vocab.BbxError
	if !errors.As(err, &failed) || failed.Code != "LEDGER_WRITE_FAILED" {
		t.Fatalf("publication: %v", err)
	}
	before := mustRead(t, filepath.Join(events, today()))
	must(t, os.Remove(snapshot))
	ids, err := l.AppendEvents(batch)
	must(t, err)
	if len(ids) != 2 || ids[0] == ids[1] || !bytes.Equal(before, mustRead(t, filepath.Join(events, today()))) {
		t.Fatalf("duplicate or lost receipts %v", ids)
	}
	files, err := os.ReadDir(events)
	must(t, err)
	if len(files) != 2 || loadDay(mustRoot(t, events), today()) == nil {
		t.Fatal("temporary file leaked or index not rebuilt")
	}
}

func TestMissingJournalPreventsAcknowledgement(t *testing.T) {
	root := mustRoot(t, t.TempDir())
	idx := newWriteIndex(root, true)
	idx.replayed["gone.jsonl"] = true
	reject(t, idx.publish())
	delete(idx.replayed, "gone.jsonl")
	idx.dirty["missing.jsonl"] = true
	reject(t, idx.publish())
}

func TestRebuildSnapshotAfterDamageAndRotation(t *testing.T) {
	logs := t.TempDir()
	port := NewFactLedger(logs)
	key := eventWithKey("old")
	id, err := port.AppendEvent(key)
	must(t, err)
	events := filepath.Join(logs, eventsName)
	snap := filepath.Join(events, snapshotName(today()))
	corrupt := []byte("not-a-snapshot")
	must(t, os.WriteFile(snap, corrupt, 0600))
	found, err := port.HasPreflightEvent(string(id))
	must(t, err)
	if !found || !bytes.Equal(mustRead(t, snap), corrupt) {
		t.Fatal("lookup changed damaged snapshot")
	}
	got, err := port.AppendEvent(key)
	must(t, err)
	if got != id || bytes.Equal(mustRead(t, snap), corrupt) {
		t.Fatal("write did not rebuild snapshot")
	}
	day := filepath.Join(events, today())
	must(t, os.Rename(day, filepath.Join(events, "2000-02-29.jsonl")))
	got, err = port.AppendEvent(key)
	must(t, err)
	if got != id {
		t.Fatal("lost pre-rotation receipt")
	}
	next, err := port.AppendEvent(eventWithKey("new"))
	must(t, err)
	if next == id {
		t.Fatal("new key aliased old day")
	}
	must(t, os.WriteFile(day, []byte(`{"event_id":"replacement","idempotency_key":"new"}`+"\n"), 0600))
	got, err = port.AppendEvent(eventWithKey("new"))
	must(t, err)
	if got != "replacement" {
		t.Fatalf("stale snapshot after truncation: %q", got)
	}
}
