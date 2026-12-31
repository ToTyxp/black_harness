package worktree_occ

import (
	"os"
	"path/filepath"
	"reflect"
	"testing"

	"bbx-go/contracts/ports/worktree/snapshot"
	"bbx-go/vocab"
)

func TestOCCUpdateContract(t *testing.T) {
	e, repo := engineRepo(t)
	opts, _ := batchExample(t)
	receipt, err := e.BatchInit(repo, opts)
	stateMust(t, err)
	f, err := ReadJSON("../../tests/fixtures/occupdate.json")
	stateMust(t, err)
	for _, raw := range f["cases"].([]any) {
		row := rowMap(raw)
		want := rowMap(row["result"])
		rowMap(want["spec"])["instance_id"] = rowMap(receipt["run"])["instance_id"]
		got, err := e.UpdateSpec(repo, *opts.RunID, "first", rowMap(row["patch"]))
		stateMust(t, err)
		if !reflect.DeepEqual(got, want) {
			t.Fatalf("got %#v want %#v", got, want)
		}
	}
	_, s, err := e.repository(repo)
	stateMust(t, err)
	locks := s.Locks()
	release, err := locks.SliceLock(*opts.RunID, "first", false)
	stateMust(t, err)
	_, err = e.UpdateSpec(repo, *opts.RunID, "first", map[string]any{})
	release()
	stateRequireCode(t, err, "SLICE_LOCK_BUSY")
}

func TestUpdateRejectsBadContext(t *testing.T) {
	e, repo := engineRepo(t)
	for _, tc := range []struct{ repo, run, sid string }{{repo, "..", "x"}, {repo, "run", ".."}, {filepath.Join(repo, "missing"), "run", "a"}, {repo, "missing", "s"}} {
		if _, err := e.UpdateSpec(tc.repo, tc.run, tc.sid, map[string]any{}); err == nil {
			t.Fatalf("accepted %+v", tc)
		}
	}
	_, err := e.UpdateSpec(repo, "run", "s", nil)
	stateRequireCode(t, err, "INVALID_SPEC_PATCH")
	row := map[string]any{"slice_id": "s", "reservation": true}
	_, err = specReservation(row)
	stateRequireCode(t, err, "LEASE_REQUIRED")
	row["claimed"] = true
	if got, err := specReservation(row); got != nil || err != nil {
		t.Fatal(got, err)
	}
	delete(row, "claimed")
	row["lease"] = map[string]any{"state": "ESCALATED", "detail": "JOB_HOST_START_FAILED"}
	_, err = specReservation(row)
	stateRequireCode(t, err, "LEASE_REQUIRED")
	row["host_released"] = true
	if got, err := specReservation(row); got != nil || err != nil {
		t.Fatal(got, err)
	}
}

func TestUpdateOwner(t *testing.T) {
	s := NewState(t.TempDir(), t.TempDir())
	item := map[string]any{"slice_id": "s", "ready": true, "reservation": true, "generation": 1, "rounds": []any{}, "spec": map[string]any{"scope": map[string]any{"allowed": []any{"src/**"}, "protected": []any{}}}}
	run := map[string]any{"run_id": "r", "target_ref": "refs/heads/feat/task", "instance_id": "i", "slices": map[string]any{"s": item}}
	patch := map[string]any{"scope": map[string]any{"allowed": []any{"src/main.go"}, "protected": []any{}}}
	_, err := updateSlice(s, run, "s", patch)
	stateRequireCode(t, err, "LEASE_REQUIRED")
	item["lease"] = map[string]any{"generation": "invalid"}
	if _, _, err = updateOwner(run, "s", patch); err == nil {
		t.Fatal("invalid lease accepted")
	}
	lease := NewLease(run, item, "request", "attempt", nil)
	_, _, err = updateOwner(run, "s", map[string]any{"goal": "not scope"})
	stateRequireCode(t, err, "LEASE_REQUIRED")
	got, row, err := updateOwner(run, "s", patch)
	stateMust(t, err)
	if got["slice_id"] != "s" || row["lease_id"] != lease["lease_id"] {
		t.Fatal(got, row)
	}
	stateMust(t, checkScopeUpdate(s, run, item, row, patch))
	if !reflect.DeepEqual(row["write_scope"], []any{"src/main.go"}) {
		t.Fatal(row)
	}
	empty := map[string]any{"scope": map[string]any{"allowed": []any{}, "protected": []any{}}}
	stateRequireCode(t, checkScopeUpdate(s, run, item, row, empty), "SPEC_INCOMPLETE")
	bad := map[string]any{"scope": map[string]any{"allowed": []any{"../escape"}}}
	if err := checkScopeUpdate(s, run, item, row, bad); err == nil {
		t.Fatal("unsafe scope accepted")
	}
}

func TestUpdateChecksCurrentProtection(t *testing.T) {
	s := NewState(t.TempDir(), t.TempDir())
	target := "refs/heads/feat/task"
	branch := snapshot.NewBranchInstanceSnapshot(vocab.BranchRef(target), "inst")
	branch.Contract.Protect = []string{"sensitive"}
	stateMust(t, SaveBranchSnapshot(s, branch, SaveSnapshotOptions{}))
	item := map[string]any{"slice_id": "s", "ready": true, "rounds": []any{}, "spec": map[string]any{"scope": map[string]any{"allowed": []any{"src/**"}, "protected": []any{}}}}
	run := map[string]any{"run_id": "r", "target_ref": target, "instance_id": "inst", "slices": map[string]any{"s": item}}
	_, err := updateSlice(s, run, "s", map[string]any{"intent": "update"})
	stateRequireCode(t, err, "BRANCH_PROTECTION_REQUIRED")
	_, err = updateSlice(s, run, "missing", nil)
	stateRequireCode(t, err, "SLICE_NOT_FOUND")
	_, err = updateSlice(s, run, "s", map[string]any{"unexpected": true})
	stateRequireCode(t, err, "BAD_SLICE_SPEC")
	run["landed"] = true
	_, err = updateSlice(s, run, "s", nil)
	stateRequireCode(t, err, "RUN_CLOSED")
	delete(run, "landed")
	run["delegation_generation"] = 1
	_, err = updateSlice(s, run, "s", nil)
	stateRequireCode(t, err, "DELEGATION_NOT_FOUND")
	delete(run, "delegation_generation")
	path, err := InstancePath(s, target, false)
	stateMust(t, err)
	stateMust(t, os.WriteFile(path, []byte("broken"), 0600))
	_, err = updateSlice(s, run, "s", nil)
	stateRequireCode(t, err, "BAD_STATE_RECORD")
	stateMust(t, os.Remove(path))
	run["run_id"] = ".."
	if _, err = updateSlice(s, run, "s", map[string]any{"intent": "update"}); err == nil {
		t.Fatal("save failed silently")
	}
}
