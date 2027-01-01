package fact_ledger

import (
	"os"
	"path/filepath"
	"testing"

	"bbx-go/contracts/ports/ledger"
)

func TestLedgerPathChecks(t *testing.T) {
	parent := t.TempDir()
	path := filepath.Join(parent, "logs")
	visit := func(dir *os.Root) error { t.Fatal("unexpected ledger directory"); return nil }
	must(t, withEvents(path, false, visit))
	must(t, os.WriteFile(path, nil, 0600))
	reject(t, withEvents(path, true, visit))
	reject(t, withEvents(path, false, visit))
	must(t, os.Remove(path))
	must(t, os.Symlink(parent, path))
	reject(t, withEvents(path, false, visit))
	must(t, os.Remove(path))
	must(t, os.Mkdir(path, 0755))
	must(t, os.Chmod(path, 0755))
	requireLedgerMode(t, path, 0755)
	must(t, os.Mkdir(filepath.Join(path, lockName), 0700))
	reject(t, withEvents(path, true, visit))
	must(t, os.Remove(filepath.Join(path, lockName)))
	events := filepath.Join(path, eventsName)
	must(t, os.WriteFile(events, nil, 0600))
	reject(t, withEvents(path, true, visit))
	must(t, os.Remove(events))
	must(t, os.Mkdir(filepath.Join(path, "data"), 0700))
	must(t, os.Symlink("data", events))
	reject(t, withEvents(path, true, visit))
	must(t, os.Remove(events))
	must(t, os.Mkdir(events, 0700))
	must(t, os.Symlink("missing", filepath.Join(events, today())))
	l := NewFactLedger(path)
	_, err := l.AppendEvent(ledger.NewFactEventInput("runtime_hook", "probe", 0))
	reject(t, err)
	if _, err := os.Stat(filepath.Join(events, "missing")); !os.IsNotExist(err) {
		t.Fatal("followed a symlink")
	}
	requireLedgerMode(t, path, 0700)
}

func requireLedgerMode(t *testing.T, path string, want os.FileMode) {
	t.Helper()
	stat, err := os.Stat(path)
	must(t, err)
	if got := stat.Mode().Perm(); got != want {
		t.Fatalf("%s: permissions %04o, want %04o", path, got, want)
	}
}

func TestClosedLedgerOperations(t *testing.T) {
	path := t.TempDir()
	root := mustRoot(t, path)
	f, err := os.Create(filepath.Join(path, "file"))
	must(t, err)
	must(t, root.Close())
	reject(t, visitEvents(root, f, nil))
	must(t, f.Close())
	reject(t, lockLedger(f, root))
	reject(t, syncDir(root))
	reject(t, appendPayload(root, f, nil))
	reject(t, saveDay(root, "closed", emptyDay()))
	reject(t, publishDay(root, f, "tmp", "snapshot", nil))
	_, _, err = refreshFile(f, nil)
	reject(t, err)
	_, err = hasReference(root, "ref")
	reject(t, err)
	reject(t, readDays(root, nil))
	_, err = newWriteIndex(root, true).find("ref", false, false)
	reject(t, err)
}

func TestStorageReadWriteFailures(t *testing.T) {
	dir := mustRoot(t, t.TempDir())
	const name = "2001-01-01.jsonl"
	must(t, dir.WriteFile(name, []byte("{\"event_id\":\"one\"}\n"), 0600))
	d, _, err := refreshDay(dir, name, nil)
	must(t, err)
	ro, err := dir.Open(name)
	must(t, err)
	defer ro.Close()
	reject(t, appendPayload(dir, ro, []byte("second")))
	wo, err := dir.OpenFile(name, os.O_APPEND|os.O_WRONLY, 0600)
	must(t, err)
	defer wo.Close()
	_, err = wo.WriteString("tail")
	must(t, err)
	reject(t, truncateTail(wo))
	_, _, err = refreshFile(wo, d)
	reject(t, err)
	must(t, dir.WriteFile("2001-01-02.jsonl", nil, 0600))
	reject(t, readDays(dir, func(_ map[string]any, _ int64) bool {
		must(t, dir.Remove("2001-01-02.jsonl"))
		return true
	}))
	if isDailyFile(dir, "2026-02-30.jsonl") {
		t.Fatal("invalid day")
	}
}
