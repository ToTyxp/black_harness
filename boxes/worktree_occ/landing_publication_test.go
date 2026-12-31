package worktree_occ

import (
	"errors"
	"math"
	"path/filepath"
	"strings"
	"testing"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

func TestLandingRecheck(t *testing.T) {
	repo, state, run, _, row := landingScenario(t, true)
	target := run["target_ref"].(string)
	tip := row["pinned_oid"].(string)
	p := landingPlan{}
	if _, err := p.inspect(repo, state, "batch"); err != nil {
		t.Fatal(err)
	}
	test := func(state *State, repo string) {
		t.Helper()
		if done, err := p.publish(repo, state, "batch", nil); done || err == nil {
			t.Fatalf("published without proof: %t %v", done, err)
		}
	}
	bad := NewState(filepath.Join(repo, "file"), "")
	test(bad, repo)
	missing := filepath.Join(repo, "absent")
	test(state, missing)
	if _, err := landingLocks(state, strings.Repeat("x", 300)); err == nil {
		t.Fatal("lock failure hidden")
	}
	if _, err := p.advance(repo, state, map[string]any{"slice_heads": map[string]any{"one": tip}}, map[string]worktree.ScopeLease{"one": {CreatedTS: math.NaN()}}, tip); err == nil {
		t.Fatal("non-finite lease")
	}
	if _, err := p.advance(repo, state, map[string]any{"slice_heads": map[string]any{}, "staged_checks": []any{}}, nil, "unknown"); err == nil {
		t.Fatal("invalid publication accepted")
	}
	p.version++
	if done, err := p.publish(repo, state, "batch", nil); done || err != nil {
		t.Fatalf("version drift %t %v", done, err)
	}
	p.version--
	p.current = "previous"
	_, err := p.publish(repo, state, "batch", nil)
	journalError(t, err, "BRANCH_CAS_FAILED")
	if retry, err := movedDuringPublication(repo, p, err); !retry || err != nil {
		t.Fatal("movement not detected", err)
	}
	p.current = run["base_sha"].(string)
	if retry, cause := movedDuringPublication(repo, p, err); retry || cause != err {
		t.Fatal("unexpected retry")
	}
	if _, err := movedDuringPublication(missing, p, err); err == nil {
		t.Fatal("read failure ignored")
	}
	sentinel := errors.New("failed")
	if retry, cause := movedDuringPublication(repo, p, sentinel); retry || cause != sentinel {
		t.Fatal("unrelated failure lost")
	}
	journalGit(t, repo, "update-ref", "-d", target)
	_, err = Land(repo, state, "batch", false)
	journalError(t, err, "TARGET_BRANCH_MISSING")
}

func TestLandingRetryBoundary(t *testing.T) {
	repo, state, run, _, _ := landingScenario(t, false)
	calls := 0
	_, err := landBatch(repo, state, "batch", true, func(_ string, _ map[string]any, _ string, _ bool) (map[string]any, error) {
		calls++
		run["revision"] = calls
		return map[string]any{}, state.SaveRun(run)
	})
	journalError(t, err, "BRANCH_CAS_FAILED")
	if calls != landingObservations {
		t.Fatal("attempt count", calls)
	}
	snap, err := LoadBranchSnapshot(state, run["target_ref"].(string))
	if err != nil {
		t.Fatal(err)
	}
	snap.Contract.Protect = []string{"file"}
	if err := SaveBranchSnapshot(state, *snap, SaveSnapshotOptions{}); err != nil {
		t.Fatal(err)
	}
	_, err = landBatch(repo, state, "batch", true, func(_ string, _ map[string]any, tip string, _ bool) (map[string]any, error) {
		return map[string]any{"commit_map": []any{map[string]any{"source_oid": tip, "landed_oid": tip, "slice_id": "one"}}}, nil
	})
	journalError(t, err, "GIT_FENCE_DENY")
	_, err = landBatch(repo, state, "batch", true, func(_ string, _ map[string]any, tip string, _ bool) (map[string]any, error) {
		return map[string]any{"landed_oid": tip, "slice_heads": map[string]any{}, "staged_checks": []any{[]any{StagedRef("batch", "one"), tip}}}, nil
	})
	journalError(t, err, "BRANCH_CAS_FAILED")
}

func TestLandingOwnerFailure(t *testing.T) {
	repo, state, run, item, _ := landingScenario(t, true)
	probe := func() {
		t.Helper()
		if _, err := Land(repo, state, "batch", false); err == nil {
			t.Fatal("expected failed observation")
		}
	}
	if _, err := Land(repo, state, "missing", false); err == nil {
		t.Fatal("missing run")
	}
	if _, err := Land(repo, NewState(filepath.Join(repo, "file"), ""), "batch", false); err == nil {
		t.Fatal("missing state")
	}
	change := func(key string, v any) {
		t.Helper()
		run[key] = v
		if err := state.SaveRun(run); err != nil {
			t.Fatal(err)
		}
		probe()
		delete(run, key)
	}
	change("merged_verified_sha", "abc")
	change("request", map[string]any{})
	item["recovery"] = map[string]any{}
	run["contract_version"] = 2
	change("request", map[string]any{})
	delete(item, "recovery")
	run["contract_version"] = 1
	run["pending_f3_landing"] = map[string]any{"x": "a"}
	change("pending_landing", map[string]any{"y": "b"})
	delete(run, "pending_f3_landing")
	run["instance_id"] = "wrong"
	if err := state.SaveRun(run); err != nil {
		t.Fatal(err)
	}
	probe()
	change("target_ref", vocab.HeadsPrefix+"feat/topic--dep-x")
}

func TestLandJournalReplay(t *testing.T) {
	repo, state, run, item, row := landingScenario(t, true)
	id := "batch"
	current, target := run["base_sha"].(string), run["target_ref"].(string)
	tip := row["pinned_oid"].(string)
	prepared := map[string]any{"landed_oid": tip, "current_tip": current, "target_ref": target, "slice_heads": map[string]any{"one": tip}}
	run["pending_f3_landing"] = prepared
	run["prepared_oid"] = tip
	probe := func() error {
		t.Helper()
		if err := state.SaveRun(run); err != nil {
			t.Fatal(err)
		}
		_, err := Land(repo, state, id, false)
		return err
	}
	if err := probe(); err == nil {
		t.Fatal("missing reservation")
	}
	disk, err := state.Run(id, true)
	if err != nil {
		t.Fatal(err)
	}
	bad := landingPlan{run: disk, target: target, current: current, version: 1}
	if ok, err := bad.publish(repo, state, id, prepared); ok || err == nil {
		t.Fatalf("reservation check %v %v", ok, err)
	}
	delete(run, "pending_f3_landing")
	delete(run, "prepared_oid")
	reservations, err := CheckPublication(state, run)
	if err != nil {
		t.Fatal(err)
	}
	leases, err := landingReservations(reservations, prepared["slice_heads"].(map[string]any))
	if err != nil {
		t.Fatal(err)
	}
	run["publication_leases"] = leases
	run["pending_f3_landing"] = prepared
	run["prepared_oid"] = "wrong"
	if err := probe(); err == nil {
		t.Fatal("wrong prepared oid")
	}
	run["prepared_oid"] = tip
	if err := Advance(repo, target, current, tip, AdvanceOptions{RequireCheckout: true}); err != nil {
		t.Fatal(err)
	}
	if err := probe(); err != nil {
		t.Fatalf("recover published: %#v", err)
	}
	delete(run, "pending_f3_landing")
	delete(run, "prepared_oid")
	delete(run, "publication_leases")
	item["pending_f3_rebase"] = map[string]any{"x": 1}
	item["pending_rebase"] = map[string]any{"x": 1}
	if err := probe(); err == nil {
		t.Fatal("double rebase journal")
	}
}
