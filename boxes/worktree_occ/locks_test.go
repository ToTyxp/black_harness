package worktree_occ

import (
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"syscall"
	"testing"

	"bbx-go/contracts/primitives/atomicio"
	"bbx-go/vocab"
)

func lockOK(t *testing.T, err error) {
	t.Helper()
	if err != nil {
		t.Fatal(err)
	}
}

func lockFailure(t *testing.T, err error, phase, code, path string) {
	t.Helper()
	var e *vocab.BbxError
	if !errors.As(err, &e) || e.Phase != phase || e.Code != code || e.Message != path {
		t.Fatalf("want %s/%s %q, got %#v", phase, code, path, err)
	}
}

func TestOCCLocksContract(t *testing.T) {
	var fixture struct {
		Cases []struct{ Run, Slice, RunPath, SlicePath, Busy, Reverse string }
	}
	data, err := os.ReadFile("../../tests/fixtures/occlocks.json")
	lockOK(t, err)
	lockOK(t, json.Unmarshal(data, &fixture))
	if len(fixture.Cases) != 3 {
		t.Fatal("missing lock fixtures")
	}
	common := t.TempDir()
	s := NewState(common, common)
	scope := s.Locks()
	for _, c := range fixture.Cases {
		run, err := s.LockPath(c.Run, nil, false)
		lockOK(t, err)
		slice, err := s.LockPath(c.Run, &c.Slice, false)
		lockOK(t, err)
		if run != filepath.Join(s.Root, c.RunPath) || slice != filepath.Join(s.Root, c.SlicePath) {
			t.Fatalf("wrong shards %q %q", run, slice)
		}
		release, err := scope.SliceLock(c.Run, c.Slice, false)
		lockOK(t, err)
		_, err = scope.SliceLock(c.Run, c.Slice, true)
		lockFailure(t, err, "lock", c.Busy, slice)
		_, err = s.Locks().SliceLock(c.Run, c.Slice, false)
		lockFailure(t, err, "lock", c.Busy, slice)
		graph, err := scope.InstanceJJLock("inst_x")
		lockOK(t, err)
		again, err := scope.InstanceJJLock("inst_x")
		lockOK(t, err)
		again()
		_, err = scope.RunLock(c.Run)
		lockFailure(t, err, "lock", c.Reverse, run)
		graph()
		release()
	}
	one, err := scope.SliceLock("a__b", "c", false)
	lockOK(t, err)
	defer one()
	two, err := scope.SliceLock("a", "b__c", false)
	lockOK(t, err)
	two()
}

func TestLockTransaction(t *testing.T) {
	dir := t.TempDir()
	s := NewState(dir, dir)
	run, err := s.LockPath("abc", nil, false)
	lockOK(t, err)
	if _, err := os.Lstat(s.Root); !os.IsNotExist(err) {
		t.Fatalf("dry run made state tree: %v", err)
	}
	scope := s.Locks()
	blocker, err := s.Locks().SliceLock("abc", "one", false)
	lockOK(t, err)
	_, err = scope.SliceTransaction("abc", "one", false)
	sid := "one"
	slice, lookupErr := s.LockPath("abc", &sid, false)
	lockOK(t, lookupErr)
	lockFailure(t, err, "lock", "SLICE_LOCK_BUSY", slice)
	blocker()
	probe := func(path, want string) {
		t.Helper()
		f, status, err := atomicio.TryLockExisting(path)
		lockOK(t, err)
		if f != nil {
			lockOK(t, f.Close())
		}
		if status != want {
			t.Fatalf("%s is %q, want %q", path, status, want)
		}
	}
	for _, path := range []string{run, filepath.Join(s.Root, vocab.PolicyLockFile), slice} {
		probe(path, "acquired")
	}
	finish, err := scope.SliceTransaction("abc", "one", true)
	lockOK(t, err)
	for _, path := range []string{run, filepath.Join(s.Root, vocab.PolicyLockFile), slice} {
		probe(path, "busy")
	}
	finish()
	probe(slice, "acquired")
	policy, err := scope.PolicyLock()
	lockOK(t, err)
	nested, err := scope.PolicyLock()
	lockOK(t, err)
	nested()
	probe(filepath.Join(s.Root, vocab.PolicyLockFile), "busy")
	policy()
	probe(filepath.Join(s.Root, vocab.PolicyLockFile), "acquired")
}

func TestLockFailures(t *testing.T) {
	dir := t.TempDir()
	s := NewState(dir, dir)
	scope := s.Locks()
	for _, name := range []string{"", ".", "..", "nested/name", "x\x00y"} {
		_, err := scope.InstanceJJLock(name)
		want := name
		if want == "" {
			want = "BAD_BRANCH_SNAPSHOT"
		}
		lockFailure(t, err, "state", "BAD_BRANCH_SNAPSHOT", want)
	}
	path := filepath.Join(dir, "fifo")
	lockOK(t, syscall.Mkfifo(path, 0600))
	_, err := acquireStateLock(path, false)
	lockFailure(t, err, "lock", "BAD_LOCK_PATH", path)
	lockOK(t, os.WriteFile(s.Root, nil, 0600))
	if _, err := scope.SliceTransaction("bad", "one", false); err == nil {
		t.Fatal("policy created in file")
	}
	if _, err := scope.InstanceJJLock("inst"); err == nil {
		t.Fatal("graph lock created in file")
	}
	if _, err := scope.SliceLock("bad", "one", false); err == nil {
		t.Fatal("slice lock created in file")
	}
	lockOK(t, os.Remove(s.Root))
	locks, err := s.Subdir(vocab.LocksSubdir, true)
	lockOK(t, err)
	lockOK(t, os.WriteFile(filepath.Join(locks, vocab.RunLocksSubdir), nil, 0600))
	if _, err := scope.SliceTransaction("bad", "one", false); err == nil {
		t.Fatal("run lock created in file")
	}
	f, status, err := atomicio.TryLockExisting(filepath.Join(s.Root, vocab.PolicyLockFile))
	lockOK(t, err)
	if status != "acquired" {
		t.Fatal("policy leaked")
	}
	lockOK(t, f.Close())
}
