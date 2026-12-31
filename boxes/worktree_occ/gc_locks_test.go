package worktree_occ

import (
	"os"
	"path/filepath"
	"slices"
	"testing"

	"bbx-go/contracts/primitives/atomicio"
	"bbx-go/vocab"
)

func gcTestState(t *testing.T) *State {
	t.Helper()
	root := t.TempDir()
	cowOK(t, os.Mkdir(filepath.Join(root, "common"), 0700))
	return NewState(filepath.Join(root, "common"), filepath.Join(root, "workspaces"))
}

func writeGCFile(t *testing.T, path, value string) {
	t.Helper()
	cowOK(t, os.MkdirAll(filepath.Dir(path), 0700))
	cowOK(t, os.WriteFile(path, []byte(value), 0600))
}

func TestGCLockContract(t *testing.T) {
	state := gcTestState(t)
	var sample struct {
		Cases []struct {
			File, Content string
			Busy, Removed bool
		}
	}
	readGCFixture(t, "occgclocks", &sample)
	_, files, err := scanGCLocks(state, nil)
	if err != nil || len(files) > 0 {
		t.Fatalf("initial scan %v %v", files, err)
	}
	cowExistence(t, state.Root, false)
	for _, c := range sample.Cases {
		path := filepath.Join(state.Root, c.File)
		writeGCFile(t, path, c.Content)
		if c.Busy {
			lock, err := atomicio.FileLock(path, false)
			cowOK(t, err)
			defer lock.Close()
		}
	}
	busy, files, err := scanGCLocks(state, nil)
	if err != nil || !busy["busy"] || len(files) != 2 {
		t.Fatalf("busy %v files %v %v", busy, files, err)
	}
	out := newGCReport()
	cowOK(t, out.collectLocks(files, nil, nil, false, false))
	if len(out["locks"].([]any)) != 2 || len(out["removed_locks"].([]string)) != 0 {
		t.Fatal(out)
	}
	for _, f := range files {
		lock, status, err := atomicio.TryLockExisting(f.path)
		if err != nil || status != "acquired" {
			t.Fatalf("held after preview: %s %v", status, err)
		}
		cowOK(t, lock.Close())
	}
	target := newGCReport()
	cowOK(t, target.collectLocks(files, nil, nil, true, true))
	if len(target["removed_locks"].([]string)) != 0 {
		t.Fatal("targeted orphan cleanup")
	}
	cowOK(t, newGCReport().collectLocks(files, nil, nil, false, true))
	for _, c := range sample.Cases {
		cowExistence(t, filepath.Join(state.Root, c.File), !c.Removed)
	}
}

func TestGCShardedBindings(t *testing.T) {
	s := gcTestState(t)
	batch := func(id, sid string) map[string]any {
		return map[string]any{"run_id": id, "slices": map[string]any{sid: map[string]any{}}}
	}
	runs := []map[string]any{batch("a", "b__c"), batch("a__b", "c")}
	id := "b__c"
	shard, err := s.LockPath("a", &id, true)
	cowOK(t, err)
	writeGCFile(t, shard, "")
	legacy := filepath.Join(s.Root, vocab.SliceLocksSubdir, "a__b__c.lock")
	writeGCFile(t, legacy, "")
	lock, err := atomicio.FileLock(legacy, false)
	cowOK(t, err)
	busy, files, err := scanGCLocks(s, runs)
	if err != nil || !busy["a"] || !busy["a__b"] || len(files) != 0 {
		t.Fatalf("ambiguous lock: %v %v %v", busy, files, err)
	}
	cowOK(t, lock.Close())
	_, files, err = scanGCLocks(s, runs)
	cowOK(t, err)
	out := newGCReport()
	cowOK(t, out.collectLocks(files, map[string]bool{"a": true, "a__b": true}, map[string]bool{"a": true}, true, true))
	if !slices.Equal(out["removed_locks"].([]string), []string{shard}) {
		t.Fatalf("expected only unambiguous shard: %v", out)
	}
	cowExistence(t, legacy, true)
	invalid := gcTestState(t)
	writeGCFile(t, invalid.Root, "not a state directory")
	if _, _, err := scanGCLocks(invalid, runs); err == nil {
		t.Fatal("ignored inaccessible lock path")
	}
}

func TestGCLockErrors(t *testing.T) {
	s := gcTestState(t)
	root := filepath.Join(s.Root, vocab.RunLocksSubdir)
	writeGCFile(t, root, "bad dir")
	fail := func() {
		t.Helper()
		if _, _, err := scanGCLocks(s, nil); err == nil {
			t.Fatal("expected lock scan error")
		}
	}
	fail()
	cowOK(t, os.Remove(root))
	cowOK(t, os.Mkdir(root, 0000))
	fail()
	cowOK(t, os.Chmod(root, 0700))
	path := filepath.Join(root, "one.lock")
	cowOK(t, os.Symlink(filepath.Join(root, "other"), path))
	fail()
	if err := newGCReport().collectLocks([]gcLock{{path, []string{"one"}}}, nil, nil, false, true); err == nil {
		t.Fatal("ignored lock probe failure")
	}
}
