package worktree_occ

import (
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"testing"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

func gcPolicy(t *testing.T, s *State) *Locks {
	t.Helper()
	l := s.Locks()
	release, err := l.PolicyLock()
	cowOK(t, err)
	t.Cleanup(release)
	return l
}

func gcTestRun(t *testing.T, s *State, id string) (map[string]any, string) {
	t.Helper()
	r := gcRun(id, "inst_"+id, "refs/heads/feature")
	r["slices"] = map[string]any{"s": map[string]any{"slice_id": "s", "ready": true}}
	d, err := s.Subdir(vocab.RunLocksSubdir, true)
	cowOK(t, err)
	name := filepath.Join(d, id+".json")
	cowOK(t, WriteJSON(name, r))
	return r, name
}

func TestGCArchiveContract(t *testing.T) {
	var frozen struct {
		Cases []struct {
			Run             string
			Sealed, Archive bool
		}
	}
	readGCFixture(t, "occgcarchive", &frozen)
	s := gcTestState(t)
	l := gcPolicy(t, s)
	eligible := map[string]bool{}
	for _, tc := range frozen.Cases {
		_, path := gcTestRun(t, s, tc.Run)
		gcCold(t, path)
		eligible["inst_"+tc.Run] = tc.Sealed
	}
	for i := 0; i < worktree.StatusRunsLimit; i++ {
		id := fmt.Sprintf("recent%d", i)
		gcTestRun(t, s, id)
		eligible["inst_"+id] = true
	}
	cowOK(t, gcArchiveRuns(s, l, eligible))
	cold, err := s.Archive(vocab.RunLocksSubdir, false)
	cowOK(t, err)
	for _, tc := range frozen.Cases {
		cowExistence(t, filepath.Join(cold, tc.Run+".json"), tc.Archive)
		cowExistence(t, filepath.Join(s.Root, vocab.RunLocksSubdir, tc.Run+".json"), !tc.Archive)
	}
	hot, err := s.HotRuns()
	if err != nil || len(hot) != worktree.StatusRunsLimit+1 {
		t.Fatalf("wrong hot window %d: %v", len(hot), err)
	}
}

func TestGCArchiveRechecks(t *testing.T) {
	s := gcTestState(t)
	l := gcPolicy(t, s)
	r, path := gcTestRun(t, s, "Run")
	r["request"] = map[string]any{"request_id": "q"}
	cowOK(t, gcArchiveRun(s, l, r))
	cowExistence(t, path, true)
	item := r["slices"].(map[string]any)["s"].(map[string]any)
	for _, state := range []string{"UNKNOWN", "ESCALATED"} {
		item["lease"] = map[string]any{"state": state}
		cowOK(t, WriteJSON(path, r))
		cowOK(t, gcArchiveRun(s, l, r))
		cowExistence(t, path, true)
	}
	item["reported"] = true
	cowOK(t, WriteJSON(path, r))
	cowOK(t, gcArchiveRun(s, l, r))
	cowExistence(t, path, false)
	cowOK(t, gcReserveRunName(s, "Run"))
	var bad *vocab.BbxError
	if !errors.As(gcReserveRunName(s, "run"), &bad) || bad.Code != "RUN_ID_CASE_CONFLICT" {
		t.Fatal("lost reserved name")
	}
	if err := gcMoveCold(s, vocab.RunLocksSubdir, "missing"); err == nil {
		t.Fatal("ignored missing source")
	}
}

func TestGCArchiveFailures(t *testing.T) {
	s := gcTestState(t)
	writeGCFile(t, s.Root, "not a directory")
	if gcMoveCold(s, "runs", "r") == nil || gcReserveRunName(s, "r") == nil || gcArchiveRuns(s, s.Locks(), nil) == nil {
		t.Fatal("ignored invalid root")
	}
	s = gcTestState(t)
	locks := gcPolicy(t, s)
	r, path := gcTestRun(t, s, "r")
	bad := filepath.Join(s.Root, vocab.ArchiveSubdir, vocab.RunNamesSubdir, "r.json")
	writeGCFile(t, bad, "{")
	gcCold(t, path)
	for i := 0; i < worktree.StatusRunsLimit; i++ {
		gcTestRun(t, s, fmt.Sprintf("other%d", i))
	}
	if gcArchiveRuns(s, locks, map[string]bool{"inst_r": true}) == nil {
		t.Fatal("ignored corrupt reserved name")
	}
	cowExistence(t, path, true)
	cowOK(t, os.Remove(bad))
	r["request"] = map[string]any{"request_id": "q"}
	cowOK(t, WriteJSON(path, r))
	writeGCFile(t, filepath.Join(s.Root, vocab.RequestsSubdir), "not a directory")
	if gcArchiveRun(s, locks, r) == nil {
		t.Fatal("ignored inaccessible request index")
	}
	for _, kind := range []string{vocab.SliceLocksSubdir, vocab.RunLocksSubdir} {
		s = gcTestState(t)
		locks = gcPolicy(t, s)
		r, _ = gcTestRun(t, s, "r")
		writeGCFile(t, filepath.Join(s.Root, vocab.LocksSubdir, kind), "not a directory")
		if gcArchiveRun(s, locks, r) == nil {
			t.Fatalf("invalid %s lock accepted", kind)
		}
	}
}
