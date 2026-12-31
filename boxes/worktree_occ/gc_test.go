package worktree_occ

import (
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/primitives/atomicio"
	"bbx-go/vocab"
)

func TestCollectContract(t *testing.T) {
	var sample struct {
		Cases []struct{ Apply, PolicyLockCreated bool }
	}
	readGCFixture(t, "occgc", &sample)
	if len(sample.Cases) == 0 {
		t.Fatal("missing collection cases")
	}
	for _, c := range sample.Cases {
		repo, head := cowRepo(t, "main", "gc")
		state := gcTestState(t)
		ref := "refs/bbx/reachable"
		cowOK(t, PublishRef(repo, ref, head))
		out, err := Collect(repo, state, nil, c.Apply, nil)
		cowOK(t, err)
		cowExistence(t, filepath.Join(state.Root, vocab.PolicyLockFile), c.PolicyLockCreated)
		if len(out["refs"].([]any)) != 1 || (len(out["removed_refs"].([]string)) == 1) != c.Apply {
			t.Fatal(out)
		}
		if out["sealed_instances"].([]string) == nil || out["historical_worktrees"].([]string) == nil {
			t.Fatal("null list")
		}
		if !c.Apply {
			cowExistence(t, state.Root, false)
		}
		if _, err := Collect(repo, state, nil, false, nil); err != nil {
			t.Fatal(err)
		}
	}
}

func TestCollectIncompletePending(t *testing.T) {
	repo, head := cowRepo(t, "main", "preserve")
	s := gcTestState(t)
	dir, err := s.Subdir(vocab.MergesSubdir, true)
	cowOK(t, err)
	path := filepath.Join(dir, ".incomplete.pending")
	const ref = "refs/bbx/preserved"
	cowOK(t, PublishRef(repo, ref, head))
	cowOK(t, WriteJSON(path, map[string]any{"main_after": head}))
	if _, err := Collect(repo, s, nil, false, nil); err == nil {
		t.Fatal("accepted missing instance identity")
	}
	cowOK(t, WriteJSON(path, map[string]any{"instance_id": "id", "main_before": head, "main_after": head, "target_ref": "refs/heads/feat/x"}))
	if _, err := Collect(repo, s, nil, true, nil); err == nil {
		t.Fatal("handed off a record without verified_sha")
	}
	cowExistence(t, path, true)
	if got, err := RefOID(repo, ref); err != nil || got != head {
		t.Fatalf("collection changed ref: %s %v", got, err)
	}
}

func TestCollectTargeted(t *testing.T) {
	repo, s, v, runs := gcPlanInput(t)
	ref := StagedRef("done", "s")
	run := runs[0]
	run["slices"].(map[string]any)["s"].(map[string]any)["staged_oid"] = v.main
	cowOK(t, WriteJSON(filepath.Join(s.Root, vocab.RunLocksSubdir, "done.json"), run))
	cowOK(t, PublishRef(repo, ref, v.main))
	cowOK(t, PublishRef(repo, "refs/bbx/orphan", v.main))
	old := filepath.Join(s.WorkspaceRoot, "done", ".recast-old")
	cowOK(t, os.MkdirAll(old, 0700))
	runLock, err := s.LockPath("done", nil, true)
	cowOK(t, err)
	lock, err := atomicio.FileLock(runLock, false)
	cowOK(t, err)
	ids := []string{"inst_done"}
	unexpected := func() ([]string, error) { t.Fatal("targeted pass consulted global cache"); return nil, nil }
	busy, err := Collect(repo, s, unexpected, true, ids)
	cowOK(t, err)
	if len(busy["removed_refs"].([]string)) > 0 || len(busy["removed_locks"].([]string)) > 0 {
		t.Fatal(busy)
	}
	cowExistence(t, old, true)
	cowOK(t, lock.Close())
	clean, err := Collect(repo, s, unexpected, true, ids)
	cowOK(t, err)
	if !slices.Equal(clean["removed_refs"].([]string), []string{ref}) {
		t.Fatal(clean)
	}
	cowExistence(t, old, false)
	cowExistence(t, runLock, false)
	cowExistence(t, filepath.Join(s.Root, vocab.RunLocksSubdir, "done.json"), true)
	if got, err := RefOID(repo, "refs/bbx/orphan"); err != nil || got != v.main {
		t.Fatalf("unexpected orphan cleanup %v %s", err, got)
	}
}

func TestCollectPolicy(t *testing.T) {
	repo, _ := cowRepo(t, "main", "policy")
	s := gcTestState(t)
	guard, err := s.Locks().PolicyLock()
	cowOK(t, err)
	out, err := Collect(repo, s, nil, false, nil)
	guard()
	if err != nil || len(out["warnings"].([]any)) != 1 {
		t.Fatalf("busy policy: %v %v", out, err)
	}
	for _, apply := range []bool{false, true} {
		bad := gcTestState(t)
		cowOK(t, os.MkdirAll(filepath.Join(bad.Root, vocab.PolicyLockFile), 0700))
		if _, err := Collect(repo, bad, nil, apply, []string{"some"}); err == nil {
			t.Fatal("accepted bad policy lock")
		}
		broken := gcTestState(t)
		writeGCFile(t, filepath.Join(broken.Root, vocab.MergesSubdir, ".bad.pending"), "bad")
		if _, err := Collect(repo, broken, nil, apply, nil); err == nil {
			t.Fatal("ignored pending branch failure")
		}
	}
	writeGCFile(t, filepath.Join(s.Root, vocab.RunLocksSubdir, "bad.json"), "{")
	if _, err := Collect(repo, s, nil, false, nil); err == nil {
		t.Fatal("broken run accepted")
	}
	f, status, err := atomicio.TryLockExisting(filepath.Join(s.Root, vocab.PolicyLockFile))
	if err != nil || status != "acquired" {
		t.Fatalf("policy lock leaked %s %v", status, err)
	}
	cowOK(t, f.Close())
}

func TestCollectFailures(t *testing.T) {
	repo, _ := cowRepo(t, "main", "failure")
	target := []string{"selected"}
	for _, path := range []string{".", "slices", "merges"} {
		s := gcTestState(t)
		writeGCFile(t, filepath.Join(s.Root, path), "blocked")
		if _, err := Collect(repo, s, nil, false, target); err == nil {
			t.Errorf("ignored %s", path)
		}
	}
	s := gcTestState(t)
	run, _ := gcTestRun(t, s, "valid")
	run["run_id"] = "../bad"
	cowOK(t, WriteJSON(filepath.Join(s.Root, vocab.RunLocksSubdir, "valid.json"), run))
	if _, err := Collect(repo, s, nil, false, target); err == nil {
		t.Fatal("unsafe run ID")
	}
	s = gcTestState(t)
	for _, kind := range []string{cowCache, worktree.ConsultArchiveDir, "bbx-guard", worktree.ReviewArchiveDir} {
		t.Run(kind, func(t *testing.T) {
			root := filepath.Join(t.TempDir(), kind)
			t.Setenv("BBX_CACHE_DIR", filepath.Dir(root))
			cowOK(t, os.Mkdir(root, 0000))
			_, err := Collect(repo, s, nil, false, nil)
			cowOK(t, os.Chmod(root, 0700))
			if err == nil {
				t.Fatal("ignored cache failure")
			}
		})
	}
	if _, err := gcDeputyRefs(filepath.Join(repo, "bad"), map[string]bool{vocab.MainRef: true}); err == nil {
		t.Fatal("invalid deputy repo")
	}
	if refs, err := gcDeputyRefs(repo, map[string]bool{vocab.MainRef: true}); err != nil || len(refs) != 1 {
		t.Fatalf("missing deputy ref %v %v", refs, err)
	}
}

func TestCollectRunProtection(t *testing.T) {
	repo, s, v, runs := gcPlanInput(t)
	id := []string{"inst_done"}
	p, err := v.gcPlan(runs, id)
	cowOK(t, err)
	out := newGCReport()
	if err := out.collectInventory(filepath.Join(repo, "gone"), s, s.Locks(), v, p, runs, nil, false); err == nil {
		t.Fatal("missing ownership recheck")
	}
	dir := filepath.Join(s.WorkspaceRoot, "done")
	cowOK(t, os.MkdirAll(dir, 0700))
	cowOK(t, os.Chmod(dir, 0))
	err = out.collectInventory(repo, s, s.Locks(), v, p, runs, nil, false)
	cowOK(t, os.Chmod(dir, 0700))
	if err == nil {
		t.Fatal("unreadable recast root")
	}
	path := filepath.Join(s.Root, vocab.RunLocksSubdir, "done.json")
	runs[0]["slices"].(map[string]any)["s"].(map[string]any)["slice_id"] = "other"
	cowOK(t, WriteJSON(path, runs[0]))
	if _, err := Collect(repo, s, nil, false, id); err == nil {
		t.Fatal("unexpected mismatched slice ID acceptance")
	}
}

func TestCollectInventoryFailures(t *testing.T) {
	for _, kind := range []string{"refs", "children", "delegations", "locks", "indexes", "archive"} {
		t.Run(kind, func(t *testing.T) {
			repo, s, v, runs := gcPlanInput(t)
			p, err := v.gcPlan(runs, nil)
			cowOK(t, err)
			l := gcPolicy(t, s)
			var files []gcLock
			switch kind {
			case "refs":
				cowOK(t, PublishRef(repo, "refs/bbx/gone", v.main))
				writeGCFile(t, filepath.Join(repo, ".git", "refs", "heads", "unreadable"), strings.Repeat("e", len(v.main))+"\n")
			case "children":
				child := filepath.Join(s.WorkspaceRoot, vocab.ChildWorktreesDir, "temp")
				cowGit(t, repo, "worktree", "add", "--detach", child, v.main)
				index := cowGit(t, child, "rev-parse", "--path-format=absolute", "--git-path", "index")
				writeGCFile(t, index, "invalid")
			case "delegations":
				writeGCFile(t, filepath.Join(s.Root, vocab.DelegationsSubdir), "invalid")
			case "locks":
				lock := filepath.Join(s.Root, "gone.lock")
				cowOK(t, os.Mkdir(lock, 0700))
				files = []gcLock{{lock, []string{"gone"}}}
			case "indexes":
				writeGCFile(t, filepath.Join(s.Root, vocab.LeasesSubdir), "not a directory")
			case "archive":
				gcCold(t, filepath.Join(s.Root, vocab.RunLocksSubdir, "done.json"))
				writeGCFile(t, filepath.Join(s.Root, vocab.ArchiveSubdir, vocab.RunNamesSubdir, "done.json"), "{")
				for i := 0; i < worktree.StatusRunsLimit; i++ {
					gcTestRun(t, s, fmt.Sprintf("new%d", i))
				}
			}
			if err := newGCReport().collectInventory(repo, s, l, v, p, runs, files, true); err == nil {
				t.Fatalf("ignored %s failure", kind)
			}
		})
	}
}
