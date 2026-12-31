package worktree_occ

import (
	"errors"
	"os"
	"path/filepath"
	"testing"

	"bbx-go/contracts/ports/worktree/snapshot"
	"bbx-go/vocab"
)

func recastFixture(t *testing.T) (string, *State, map[string]any, map[string]any) {
	t.Helper()
	repo, base, _ := replayTestRepo(t, "src/f", "a", "src/g", "b")
	state := NewState(filepath.Join(repo, ".git"), t.TempDir())
	state.Primary = repo
	state.ConfigDir = t.TempDir()
	run, item := replayInput(base)
	target, err := ChildRef("topic")
	if err != nil {
		t.Fatal(err)
	}
	b := snapshot.NewBranchInstanceSnapshot(vocab.BranchRef(target), "inst_x")
	b.Contract.Goal = "task"
	if err := SaveBranchSnapshot(state, b, SaveSnapshotOptions{}); err != nil {
		t.Fatal(err)
	}
	run["target_ref"], run["instance_id"] = target, b.InstanceID
	item["wt_real"] = WorkerPath(state, "R", "S")
	roundObject(item["spec"])["instance_id"] = b.InstanceID
	return repo, state, run, item
}

func TestOCCRecastContract(t *testing.T) {
	fixture, err := ReadJSON("../../tests/fixtures/occ_recast.json")
	if err != nil {
		t.Fatal(err)
	}
	cases := roundList(fixture["cases"])
	if len(cases) != 2 || fixture["baseline"] != "34b70c13aa33e8052f001f2d97695b91aea87f88" {
		t.Fatal("missing recast fixture")
	}
	repo, state, run, item := recastFixture(t)
	item["rounds"] = []any{map[string]any{"owner_pid": os.Getpid(), "state": "started"}}
	for _, raw := range cases {
		tc := roundObject(raw)
		result, err := Recast(repo, state, run, roundText(tc["sid"]), "retry", nil)
		var e *vocab.BbxError
		if result != nil || !errors.As(err, &e) || e.Phase != tc["phase"] || e.Code != tc["code"] || e.Message != tc["message"] {
			t.Fatalf("expected %v, got %v %#v", tc, result, err)
		}
	}
	item["rounds"] = []any{}
	result, err := Recast(repo, state, run, "S", "retry", nil)
	if err != nil || result["reason"] != "retry" || result["previous_head_source"] != "ledger" || result["head_sha"] != run["base_sha"] || item["generation"] != 2 {
		t.Fatalf("receipt %+v, error %#v", result, err)
	}
	stored, err := state.Run("R", true)
	if err != nil || roundObject(roundObject(stored["slices"])["S"])["generation"] != 2 {
		t.Fatalf("persisted %+v %v", stored, err)
	}
}
func TestRecastRefEvidence(t *testing.T) {
	repo, state, run, item := recastFixture(t)
	pending := map[string]any{"previous_head_source": "ledger", "previous_head_sha": "wrong"}
	item["pending_recast"] = pending
	_, err := Recast(repo, state, run, "S", "retry", nil)
	requireRebaseError(t, err, "RECAST_INTERRUPTED")
	pending["previous_head_sha"] = item["head_sha"]
	pending["previous_head_source"] = "unknown"
	if ok, err := matchesRecastRecord(repo, "R", "S", item, pending, ""); err != nil || ok {
		t.Fatalf("unknown source %v %v", ok, err)
	}
	pending["previous_head_source"] = "imported_ref"
	if ok, err := matchesRecastRecord(repo, "R", "S", item, pending, ""); err != nil || ok {
		t.Fatalf("unowned ref %v %v", ok, err)
	}
	missing := filepath.Join(repo, "missing")
	if _, err := withdrawDraft(missing, state, run, item, nil, "", "", "retry"); err == nil {
		t.Fatal("lost imported ref history")
	}
	rebaseGit(t, repo, "update-ref", ImportedRef("R", "S"), roundText(item["head_sha"]))
	record, err := recastRecord(repo, run, item, "retry")
	if err != nil || record["previous_head_source"] != "imported_ref" {
		t.Fatalf("record %v %v", record, err)
	}
	pending["archive"] = filepath.Join(repo, "wrong")
	if ok, err := matchesRecastRecord(repo, "R", "S", item, pending, ""); err != nil || ok {
		t.Fatalf("invalid archive %v %v", ok, err)
	}
	delete(pending, "archive")
	attempt := map[string]any{"state": "started", "round_id": "r1"}
	item["rounds"] = []any{attempt}
	receipt, err := withdrawDraft(repo, state, run, item, map[string]any{"generation": 1}, "", "imported", "retry")
	if err != nil || receipt["abandoned_rebase"] == nil || receipt["abandoned_imported_oid"] != "imported" ||
		attempt["reason"] != "SLICE_RECAST" || attempt["state"] != "finished" || item["recast_after_round_id"] != "r1" {
		t.Fatalf("retire %v %v", receipt, err)
	}
	if _, err := withdrawDraft(missing, state, run, item, nil, "", "", "retry"); err == nil {
		t.Fatal("lost repo")
	}
}

func TestRecastErrors(t *testing.T) {
	repo, state, run, item := recastFixture(t)
	item["reservation"] = true
	_, err := Recast(repo, state, run, "S", "retry", nil)
	requireRebaseError(t, err, "LEASE_REQUIRED")
	delete(item, "reservation")
	run["landed"] = map[string]any{"landed_oid": "done"}
	_, err = Recast(repo, state, run, "S", "retry", nil)
	requireRebaseError(t, err, "RUN_CLOSED")
	delete(run, "landed")
	item["pending_f3_rebase"] = map[string]any{}
	_, err = Recast(repo, state, run, "S", "retry", nil)
	requireRebaseError(t, err, "REBASE_INTERRUPTED")
	delete(item, "pending_f3_rebase")
	if _, err = Recast(repo, state, run, "S", "retry", func(string) error { return os.ErrPermission }); !errors.Is(err, os.ErrPermission) {
		t.Fatal(err)
	}
	item["head_sha"] = "unowned"
	if _, err = Recast(repo, state, run, "S", "retry", nil); err == nil {
		t.Fatal("unowned head")
	}
	item["head_sha"] = run["base_sha"]
	run["bad"] = make(chan int)
	if _, err = withdrawDraft(repo, state, run, item, nil, "", "", "retry"); err == nil {
		t.Fatal("failed store accepted")
	}
	item["staged_round_id"] = "r1"
	if _, err = withdrawDraft(repo, state, run, item, nil, "unowned", "", "retry"); err == nil {
		t.Fatal("failed journal accepted")
	}
	pending := roundObject(item["pending_recast"])
	if pending["old_staged_oid"] != "unowned" || pending["old_staged_round_id"] != "r1" {
		t.Fatalf("journal %+v", pending)
	}
	delete(run, "bad")
	if _, err = withdrawDraft(repo, state, run, item, nil, "unowned", "", "retry"); err == nil {
		t.Fatal("retired unowned stage")
	}
}
