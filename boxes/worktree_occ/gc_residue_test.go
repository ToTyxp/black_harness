package worktree_occ

import (
	"os"
	"path/filepath"
	"testing"

	"bbx-go/vocab"
)

func TestGCIndexContract(t *testing.T) {
	s := gcTestState(t)
	var sample struct {
		Cases []struct {
			Path               string
			Registered, Remove bool
		}
	}
	readGCFixture(t, "occgcresidue", &sample)
	d, err := s.Subdir(vocab.LeasesSubdir, true)
	cowOK(t, err)
	run := gcRun("active", "inst_active", vocab.MainRef)
	item := map[string]any{"slice_id": "one", "lease": map[string]any{"run_id": "active", "slice_id": "one", "state": "UNKNOWN"}}
	run["slices"] = map[string]any{"one": item}
	runs := []map[string]any{run}
	for _, row := range sample.Cases {
		writeGCFile(t, filepath.Join(d, row.Path), "{}")
	}
	live, err := gcLeaseNames(runs)
	cowOK(t, err)
	for _, row := range sample.Cases {
		if live[row.Path] != row.Registered {
			t.Fatalf("%s lease names %v", row.Path, live)
		}
	}
	symlink := filepath.Join(d, "gone+link.json")
	cowOK(t, os.Symlink("active+one.json", symlink))
	out := newGCReport()
	cowOK(t, out.collectIndexes(s, runs, nil, true, true))
	if len(out["leases"].([]any)) != 0 {
		t.Fatal("targeted unrelated lease")
	}
	cowOK(t, out.collectIndexes(s, runs, nil, false, true))
	if len(out["removed_leases"].([]string)) != 1 {
		t.Fatal(out)
	}
	for _, row := range sample.Cases {
		cowExistence(t, filepath.Join(d, row.Path), !row.Remove)
	}
	cowExistence(t, symlink, true)
	item["lease"].(map[string]any)["generation"] = "invalid"
	if out.collectIndexes(s, runs, nil, false, true) == nil {
		t.Fatal("bad lease ignored")
	}
}

func TestGCResidueDirectories(t *testing.T) {
	s := gcTestState(t)
	for _, name := range []string{"pending", "old", "stale", "nonempty", "children", ".other", ".branches/inst_active", ".branches/inst_sealed"} {
		cowOK(t, os.MkdirAll(filepath.Join(s.WorkspaceRoot, name), 0700))
	}
	writeGCFile(t, filepath.Join(s.WorkspaceRoot, "nonempty", "keep"), "original")
	known := map[string]bool{"pending": true, "old": true}
	settled := map[string]bool{"old": true}
	active := map[string]bool{"inst_active": true}
	out := newGCReport()
	cowOK(t, out.collectDirectories(s, known, settled, map[string]bool{"inst_sealed": true}, active, true))
	if len(out["removed_directories"].([]string)) != 2 {
		t.Fatal(out)
	}
	cowExistence(t, filepath.Join(s.WorkspaceRoot, "old"), false)
	cowExistence(t, filepath.Join(s.WorkspaceRoot, ".branches", "inst_sealed"), false)
	cowExistence(t, filepath.Join(s.WorkspaceRoot, "stale"), true)
	cowOK(t, out.collectDirectories(s, known, settled, nil, active, true))
	if len(out["removed_directories"].([]string)) != 3 {
		t.Fatal(out)
	}
	cowExistence(t, filepath.Join(s.WorkspaceRoot, ".branches", "inst_active"), true)
	cowExistence(t, filepath.Join(s.WorkspaceRoot, "nonempty", "keep"), true)
}

func TestGCResidueFailures(t *testing.T) {
	out := newGCReport()
	s := gcTestState(t)
	d, err := s.Subdir(vocab.LeasesSubdir, true)
	cowOK(t, err)
	writeGCFile(t, filepath.Join(d, "stale.json"), "{}")
	old := filepath.Join(s.WorkspaceRoot, "old")
	cowOK(t, os.MkdirAll(old, 0700))
	for _, path := range []string{d, s.WorkspaceRoot} {
		for _, mode := range []os.FileMode{0000, 0500} {
			cowOK(t, os.Chmod(path, mode))
			if path == d {
				err = out.collectIndexes(s, nil, nil, false, true)
			} else {
				err = out.collectDirectories(s, nil, nil, nil, nil, true)
			}
			cowOK(t, os.Chmod(path, 0700))
			if err == nil {
				t.Fatalf("unreported permission error %s %v", path, mode)
			}
		}
	}
	cowOK(t, os.Chmod(old, 0000))
	err = out.collectDirectories(s, nil, nil, nil, nil, true)
	cowOK(t, os.Chmod(old, 0700))
	if err == nil {
		t.Fatal("unreadable directory accepted")
	}
	bad := gcTestState(t)
	writeGCFile(t, bad.Root, "bad")
	if err := out.collectIndexes(bad, nil, nil, false, false); err == nil {
		t.Fatal("bad lease root ignored")
	}
}
