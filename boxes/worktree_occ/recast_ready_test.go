package worktree_occ

import (
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"testing"

	"bbx-go/contracts/ports/worktree/snapshot"
)

func initRecast(t *testing.T) (string, *State, map[string]any, map[string]any) {
	t.Helper()
	repo, state, j := journalScenario(t)
	snap := snapshot.NewBranchInstanceSnapshot("refs/heads/feat/recast", "inst_r")
	if err := SaveBranchSnapshot(state, snap, SaveSnapshotOptions{}); err != nil {
		t.Fatal(err)
	}
	run := map[string]any{"run_id": "r", "instance_id": "inst_r", "target_ref": string(snap.TargetRef), "landed": nil, "pending_landing": nil, "base_sha": j.Record["main_before"]}
	item := map[string]any{"slice_id": "one", "wt_real": WorkerPath(state, "r", "one"), "ready": false, "spec": map[string]any{"instance_id": "inst_r"}, "rounds": []any{}, "attempts_used": 0, "session_id": nil, "head_sha": run["base_sha"], "base_sha": run["base_sha"], "pending_recast": nil, "pending_rebase": nil, "staged_oid": nil, "pending_stage": nil}
	run["slices"] = map[string]any{"one": item}
	return repo, state, run, item
}

func TestRecastReadyContract(t *testing.T) {
	raw, err := os.ReadFile("../../tests/fixtures/occ_recast_ready.json")
	if err != nil {
		t.Fatal(err)
	}
	var f struct {
		Cases []struct {
			Attempts int
			Ready    bool
			Code     string
		}
	}
	if err := json.Unmarshal(raw, &f); err != nil || len(f.Cases) == 0 {
		t.Fatal("fixture", err)
	}
	repo, state, run, item := initRecast(t)
	for _, c := range f.Cases {
		item["ready"], item["attempts_used"] = false, c.Attempts
		err := RecastReady(repo, state, run, "one", item, nil)
		if c.Code != "" {
			journalError(t, err, c.Code)
		} else if err != nil {
			t.Fatal(err)
		}
		if item["ready"] != c.Ready {
			t.Fatalf("state drift: %v", item)
		}
	}
}

func TestRecastBranchGuards(t *testing.T) {
	repo, state, run, item := initRecast(t)
	validate := func() error { return validateRecast(repo, state, run, "one", item, nil) }
	if err := RecastReady(repo, state, run, "other", item, nil); err == nil {
		t.Fatal("wrong worker")
	}
	run["instance_id"] = "replacement"
	journalError(t, validate(), "BRANCH_INSTANCE_MISMATCH")
	run["instance_id"] = "inst_r"
	run["prepared_oid"] = "held"
	journalError(t, validate(), "LEASE_MISMATCH")
	delete(run, "prepared_oid")
	run["publication_leases"] = []map[string]any{{"slice_id": "two"}}
	journalError(t, validate(), "LEASE_MISMATCH")
	delete(run, "publication_leases")
	item["lease"] = map[string]any{"state": "SUBMITTED"}
	journalError(t, validate(), "LEASE_MISMATCH")
	delete(item, "lease")
	item["rounds"] = []any{map[string]any{"state": "started", "attempt_states": map[string]any{"attempt": "selected"}}}
	journalError(t, validate(), "LEASE_REQUIRED")
	item["rounds"].([]any)[0].(map[string]any)["ended_at"] = ""
	journalError(t, validate(), "LEASE_REQUIRED")
	item["rounds"] = []any{}
	run["landed"] = map[string]any{"landed_oid": "done"}
	if err := RecastReady(repo, state, run, "one", item, nil); err == nil {
		t.Fatal("closed run")
	}
	run["landed"] = nil
	denied := errors.New("fenced")
	err := RecastReady(repo, state, run, "one", item, func(path string) error {
		if path != filepath.Join(repo, ".git") {
			t.Fatalf("fence %s", path)
		}
		return denied
	})
	if !errors.Is(err, denied) || item["ready"] != false {
		t.Fatalf("fence %v %v", err, item)
	}
	item["ready"] = true
	if err := RecastReady(repo, state, run, "one", item, func(string) error { return denied }); err != nil {
		t.Fatal(err)
	}
}
