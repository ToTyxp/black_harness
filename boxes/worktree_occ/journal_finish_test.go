package worktree_occ

import (
	"encoding/json"
	"maps"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"strings"
	"testing"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/ports/worktree/snapshot"
	"bbx-go/contracts/primitives/atomicio"
	"bbx-go/vocab"
)

func TestJournalFinishContract(t *testing.T) {
	data, err := os.ReadFile("../../tests/fixtures/occ_journal_finish.json")
	if err != nil {
		t.Fatal(err)
	}
	var f struct {
		Receipt map[string]any
		Cases   []struct {
			Skip      bool
			Recovered []string
		}
	}
	if err := json.Unmarshal(data, &f); err != nil || len(f.Cases) == 0 {
		t.Fatal("journal fixture", err)
	}
	repo := t.TempDir()
	state := NewState(filepath.Join(repo, ".git"), filepath.Join(repo, "work"))
	record := maps.Clone(f.Receipt)
	record["cleanup"] = false
	j := PendingMerge{filepath.Join(repo, "merge.json"), filepath.Join(repo, ".merge.pending"), record}
	marker(t, j.PendingPath, record)
	for _, c := range f.Cases {
		skip := ""
		if c.Skip {
			skip = j.PendingPath
		}
		got, err := FinishIncludedMerges(repo, state, []PendingMerge{j}, skip)
		if err != nil || !slices.Equal(slices.Sorted(maps.Keys(got)), c.Recovered) {
			t.Fatalf("finish: %v %#v", got, err)
		}
		existsJournal(t, j.PendingPath, c.Skip)
		if !c.Skip {
			receipt, err := ReadJSON(j.Path)
			if err != nil || !reflect.DeepEqual(receipt, f.Receipt) {
				t.Fatalf("receipt %v %v", receipt, err)
			}
		}
	}
}

func journalScenario(t *testing.T) (string, *State, PendingMerge) {
	t.Helper()
	repo, base, tip, _, _ := journalRepo(t)
	state := NewState(filepath.Join(repo, ".git"), filepath.Join(repo, "work"))
	dir, err := state.Subdir(vocab.MergesSubdir, true)
	if err != nil {
		t.Fatal(err)
	}
	row := map[string]any{"target_ref": "refs/heads/feat/journal", "instance_id": "inst_j", "main_before": base, "main_after": tip, "verified_sha": tip, "run_ids": []any{"job"}, "slice_dispositions": map[string]any{}, "dest_ref": vocab.MainRef}
	return repo, state, PendingMerge{filepath.Join(dir, "entry.json"), filepath.Join(dir, ".entry.pending"), row}
}

func TestJournalBranchRecovery(t *testing.T) {
	repo, state, j := journalScenario(t)
	target := j.Record["target_ref"].(string)
	_, err := ActiveBranch(repo, state, target)
	journalError(t, err, "CHILD_WORKTREE_REQUIRED")
	if _, err := SaveRun(state, map[string]any{"run_id": "job", "target_ref": target, "instance_id": "inst_j", "slices": map[string]any{}}); err != nil {
		t.Fatal(err)
	}
	snap := snapshot.NewBranchInstanceSnapshot(vocab.BranchRef(target), "inst_j")
	if err := SaveBranchSnapshot(state, snap, SaveSnapshotOptions{}); err != nil {
		t.Fatal(err)
	}
	history := maps.Clone(j.Record)
	history["merged_at"] = UTCNow()
	marker(t, historyPath(j.Path), history)
	marker(t, j.PendingPath, j.Record)
	_, err = ActiveBranch(repo, state, target)
	journalError(t, err, "BRANCH_INSTANCE_SEALED")
	existsJournal(t, j.PendingPath, false)
	existsJournal(t, j.Path, true)
	run, err := state.Run("job", true)
	if err != nil || run["merged_verified_sha"] != j.Record["verified_sha"] {
		t.Fatalf("run was not sealed: %v %v", run, err)
	}
	selected, err := BranchRuns(state, target)
	if err != nil || len(selected) != 1 || selected["job"]["merged_verified_sha"] != j.Record["verified_sha"] {
		t.Fatalf("filtered runs %v %v", selected, err)
	}
	marker(t, j.PendingPath, j.Record)
	unlock, err := BranchPolicy(repo, state, target, "job2")
	if err != nil {
		t.Fatal(err)
	}
	unlock()
	existsJournal(t, j.PendingPath, false)
	if _, err := finishMergeJournal(repo, state, j, true); err != nil {
		t.Fatal(err)
	}
	if got, err := LoadBranchSnapshot(state, target); err != nil || got != nil {
		t.Fatalf("remaining child %v %v", got, err)
	}
}

func TestJournalChildCleanup(t *testing.T) {
	repo, state, j := journalScenario(t)
	target := j.Record["target_ref"].(string)
	_, _, _, child, err := Child(repo, state, target, snapshot.DefaultBranchContract(), worktree.DefaultCoordinator)
	if err != nil {
		t.Fatal(err)
	}
	j.Record["instance_id"] = child.InstanceID
	marker(t, j.PendingPath, []any{})
	if err := sealChild(repo, state, j, j.Record, true); err == nil {
		t.Fatal("invalid cleanup marker")
	}
	marker(t, j.PendingPath, j.Record)
	if _, err := finishMergeJournal(repo, state, j, true); err != nil {
		t.Fatalf("cleanup: %#v", err)
	}
	existsJournal(t, j.PendingPath, false)
	if got, err := RefOID(repo, target); err != nil || got != "" {
		t.Fatalf("child ref %q %v", got, err)
	}
}

func TestJournalErrors(t *testing.T) {
	repo, state, j := journalScenario(t)
	target := j.Record["target_ref"].(string)
	invalid := NewState(filepath.Join(repo, "file"), "")
	if _, err := BranchRuns(invalid, target); err == nil {
		t.Fatal("unreadable run index")
	}
	if _, err := ActiveBranch(repo, invalid, target); err == nil {
		t.Fatal("accepted invalid merge directory")
	}
	if _, err := BranchPolicy(repo, invalid, target, ""); err == nil {
		t.Fatal("acquired invalid policy lock")
	}
	marker(t, j.PendingPath, []any{})
	if _, err := ActiveBranch(repo, state, target); err == nil {
		t.Fatal("invalid pending records")
	}
	j.Record["run_ids"] = []any{"bad..id"}
	marker(t, j.PendingPath, j.Record)
	_, err := BranchPolicy(repo, state, target, "")
	journalError(t, err, "BAD_RUN_ID")
	j.Record["run_ids"] = []any{"job"}
	marker(t, j.PendingPath, j.Record)
	marker(t, j.Path, map[string]any{"target_ref": "wrong"})
	_, err = BranchPolicy(repo, state, target, "")
	journalError(t, err, "MERGE_RECORD_CONFLICT")
	if _, err := BranchPolicy(repo, state, target, strings.Repeat("x", 300)); err == nil {
		t.Fatal("run lock failure hidden")
	}
	marker(t, j.Path, []any{})
	if _, err := finishMergeJournal(repo, state, j, false); err == nil {
		t.Fatal("bad receipt")
	}
	if err := os.Remove(j.Path); err != nil {
		t.Fatal(err)
	}
	j.Record["run_ids"] = 1
	if _, err := finishMergeJournal(repo, state, j, false); err == nil {
		t.Fatal("bad run ids")
	}
	j.Record["run_ids"] = []any{"job"}
	j.Record["verified_sha"] = j.Record["main_before"]
	_, err = finishMergeJournal(repo, state, j, false)
	journalError(t, err, "MERGE_RECORD_CONFLICT")
	j.Record["verified_sha"] = j.Record["main_after"]
	bad := j
	bad.Path = filepath.Join(repo, "absent", "record.json")
	if _, err := finishMergeJournal(repo, state, bad, false); err == nil {
		t.Fatal("receipt write failed")
	}
	path, err := state.RecordPath(vocab.RunLocksSubdir, "job")
	if err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(filepath.Dir(path), 0700); err != nil {
		t.Fatal(err)
	}
	marker(t, path, []any{})
	if _, err := finishMergeJournal(repo, state, j, false); err == nil {
		t.Fatal("bad run ignored")
	}
	if err := os.Remove(path); err != nil {
		t.Fatal(err)
	}
	j.Record["delegation_id"] = "unknown"
	if _, err := finishMergeJournal(repo, state, j, false); err == nil {
		t.Fatal("missing delegation")
	}
	delete(j.Record, "delegation_id")
	if err := os.Remove(j.PendingPath); err != nil {
		t.Fatal(err)
	}
	if err := os.Mkdir(j.PendingPath, 0700); err != nil {
		t.Fatal(err)
	}
	if _, err := finishMergeJournal(repo, state, j, false); err == nil {
		t.Fatal("journal removal error")
	}
	snap := snapshot.NewBranchInstanceSnapshot(vocab.BranchRef(target), "inst_j")
	if err := SaveBranchSnapshot(state, snap, SaveSnapshotOptions{}); err != nil {
		t.Fatal(err)
	}
	marker(t, historyPath(j.Path), []any{})
	if _, err := finishMergeJournal(repo, state, j, false); err == nil {
		t.Fatal("bad history ignored")
	}
	journalError(t, sealChild(filepath.Join(repo, "absent"), state, j, j.Record, false), "GIT_FAILED")
}

func TestJournalParentIdentity(t *testing.T) {
	repo, state, j := journalScenario(t)
	dest := "refs/heads/feat/parent"
	snap := snapshot.NewBranchInstanceSnapshot(vocab.BranchRef(dest), "inst_p")
	if err := SaveBranchSnapshot(state, snap, SaveSnapshotOptions{}); err != nil {
		t.Fatal(err)
	}
	id := snap.InstanceID
	oid := vocab.CommitOID(j.Record["verified_sha"].(string))
	m := worktree.MergedChildRecord{ChildRef: "refs/heads/feat/journal", InstanceID: "inst_j", VerifiedSHA: oid, ParentAfter: oid, ParentBefore: vocab.CommitOID(j.Record["main_before"].(string)), ChangedFiles: []string{}, MergeParents: []vocab.CommitOID{}}
	rec := worktree.MergeReceipt{MergedChild: &m, ParentInstanceID: &id, DestRef: vocab.BranchRef(dest), MainAfter: oid, VerifiedSHA: oid}
	for range 2 {
		if err := reconcileParent(state, rec); err != nil {
			t.Fatal(err)
		}
	}
	parent, err := LoadBranchSnapshot(state, dest)
	if err != nil || len(parent.MergedChildren) != 1 {
		t.Fatalf("parent: %v %v", parent, err)
	}
	id = "replaced"
	if err := reconcileParent(state, rec); err != nil {
		t.Fatal(err)
	}
	j.Record["dest_ref"] = dest
	j.Record["parent_instance_id"] = snap.InstanceID
	m.ParentAfter = m.ParentBefore
	row, err := RecordMap(m)
	if err != nil {
		t.Fatal(err)
	}
	j.Record["merged_child"] = row
	_, err = finishMergeJournal(repo, state, j, false)
	journalError(t, err, "MERGE_RECORD_CONFLICT")
}

func TestJournalRunWriteFailure(t *testing.T) {
	repo, state, j := journalScenario(t)
	row := map[string]any{"run_id": "job", "target_ref": j.Record["target_ref"], "instance_id": j.Record["instance_id"], "slices": map[string]any{}}
	if _, err := SaveRun(state, row); err != nil {
		t.Fatal(err)
	}
	path, err := state.RecordPath(vocab.RunLocksSubdir, "job")
	if err != nil {
		t.Fatal(err)
	}
	if err := os.Chmod(filepath.Dir(path), 0500); err != nil {
		t.Fatal(err)
	}
	defer os.Chmod(filepath.Dir(path), 0700)
	if _, err := FinishIncludedMerges(repo, state, []PendingMerge{j}, ""); err == nil {
		t.Fatal("sealed without persisting run")
	}
	existsJournal(t, j.Path, false)
	j.Record["run_ids"] = 1
	if _, err := FinishIncludedMerges(repo, state, []PendingMerge{j}, ""); err == nil {
		t.Fatal("invalid owners ignored")
	}
}

func TestJournalRegistrationError(t *testing.T) {
	repo, state, j := journalScenario(t)
	target := j.Record["target_ref"].(string)
	parent := snapshot.NewBranchInstanceSnapshot(vocab.BranchRef(target), "inst_j")
	if err := SaveBranchSnapshot(state, parent, SaveSnapshotOptions{}); err != nil {
		t.Fatal(err)
	}
	wt := ChildPath(state, target)
	if err := os.MkdirAll(wt, 0700); err != nil {
		t.Fatal(err)
	}
	if removed, err := recoverRemovedChild(filepath.Join(repo, "absent"), state, target); err == nil || removed {
		t.Fatalf("removed without registration evidence: %v %v", removed, err)
	}
}

func TestJournalReentrantRun(t *testing.T) {
	repo, state, j := journalScenario(t)
	marker(t, j.PendingPath, j.Record)
	locks := state.Locks()
	release, err := BranchPolicyWithLocks(repo, state, j.Record["target_ref"].(string), "next", locks)
	if err != nil {
		t.Fatal(err)
	}
	nested, err := locks.RunLock("job")
	if err != nil {
		release()
		t.Fatal(err)
	}
	nested()
	path, err := state.LockPath("job", nil, false)
	if err != nil {
		release()
		t.Fatal(err)
	}
	check := func(want string) {
		t.Helper()
		f, status, err := atomicio.TryLockExisting(path)
		if f != nil {
			f.Close()
		}
		if err != nil || status != want {
			t.Errorf("job lock %q, want %q: %v", status, want, err)
		}
	}
	check("busy")
	release()
	check("acquired")
}
