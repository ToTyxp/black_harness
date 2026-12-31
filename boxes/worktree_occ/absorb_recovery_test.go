package worktree_occ

import (
	"errors"
	"os"
	"path/filepath"
	"reflect"
	"testing"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/ports/worktree/snapshot"
	"bbx-go/contracts/primitives/runtimeenv"
	"bbx-go/vocab"
)

func requireAbsorbCode(t *testing.T, err error, code string) {
	t.Helper()
	var failure *vocab.BbxError
	if !errors.As(err, &failure) || failure.Code != code {
		t.Fatalf("expected %s, got %#v", code, err)
	}
}

func TestAbsorbJournalContract(t *testing.T) {
	fixture, err := ReadJSON("../../tests/fixtures/occrecover.json")
	if err != nil {
		t.Fatal(err)
	}
	rows := []any{map[string]any{"slice_id": "a", "lease_id": "la"}, map[string]any{"slice_id": "b", "lease_id": "lb"}}
	run := map[string]any{"run_id": "r", "slices": map[string]any{"a": map[string]any{}, "b": map[string]any{}}, "publication_leases": rows}
	for _, tc := range fixture["cases"].([]any) {
		c := tc.(map[string]any)
		journal := map[string]any{"mode": "absorb_group", "lease_ids": c["lease_ids"], "group_verifies": map[string]any{"a": map[string]any{}}, "first_failure": c["first_failure"]}
		got, err := journalRows(run, journal)
		if want, ok := c["error"].(string); ok {
			requireAbsorbCode(t, err, want)
			continue
		}
		if err != nil || len(got) != 1 || !reflect.DeepEqual(got[0], c["prefix"].([]any)[0]) {
			t.Errorf("prefix %v %v", got, err)
		}
	}
}

func absorbFixture(t *testing.T) (string, *State, map[string]any) {
	t.Helper()
	repo := gitTestRepo(t)
	head := gitTestCommit(t, repo, "base.txt", "base\n")
	s := NewState(filepath.Join(repo, ".git"), filepath.Join(runtimeenv.ResolveCanonicalPath(t.TempDir()), "workspace"))
	s.ConfigDir = t.TempDir()
	target, err := ChildRef("absorb")
	if err != nil {
		t.Fatal(err)
	}
	child, _, _, b, err := Child(repo, s, target, snapshot.DefaultBranchContract(), "")
	if err != nil {
		t.Fatal(err)
	}
	items := map[string]any{}
	run := map[string]any{"run_id": "job", "target_ref": target, "instance_id": b.InstanceID, "slices": items, "base_sha": head, "child_wt": child, "planned_slices": []any{"a", "b"}, "pending_landing": nil, "pending_f3_landing": nil, "partial_landed": nil, "landed": nil}
	for _, sid := range []string{"a", "b"} {
		spec := map[string]any{"scope": map[string]any{"allowed": []any{"src/**"}, "protected": []any{}}, "verify_cmd": "git ls-files"}
		item := map[string]any{"slice_id": sid, "ready": true, "reservation": true, "generation": 1, "spec": spec}
		items[sid] = item
		row := NewLease(run, item, "request-"+sid, "attempt-"+sid, []worktree.ReadPin{})
		item["lease"] = row
		Transition(row, "SUBMITTED", "", map[string]any{"candidate_oid": head})
		attempt := map[string]any{"spec": spec, "ok": true, "lease_id": row["lease_id"], "generation": row["generation"], "pinned_oid": head, "base_sha": head, "budget": map[string]any{"attempt_id": row["attempt_id"]}, "turn": map[string]any{"deliverables": []any{}}}
		item["rounds"] = []any{attempt}
		if _, err := RequireOwner(run, item, row["lease_id"].(string), "SUBMITTED"); err != nil {
			t.Fatalf("submitted owner: %#v", err)
		}
	}
	return repo, s, run
}

func absorbLocks(t *testing.T, s *State) *Locks {
	t.Helper()
	locks := s.Locks()
	policy, err := locks.PolicyLock()
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(policy)
	run, err := locks.RunLock("job")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(run)
	return locks
}

func singleJournal(run map[string]any) map[string]any {
	a := absorbMap(absorbSlice(run, "a")["lease"])
	b := absorbMap(absorbSlice(run, "b")["lease"])
	return map[string]any{"lease_id": a["lease_id"], "slice_heads": map[string]any{"a": run["base_sha"]}, "landed_oid": run["base_sha"], "target_ref": run["target_ref"], "current_tip": run["base_sha"], "advanced": true, "partial": true, "verify": map[string]any{"command": "git ls-files", "ok": true},
		"first_failure": map[string]any{"slice_id": "b", "lease_id": b["lease_id"], "reason": "VERIFY_NONZERO_EXIT", "join_verify": map[string]any{"ok": false, "command": "bad"}, "failure_attribution": map[string]any{"failure_class": "interaction_failure"}}}
}

func TestAbsorbPartialRecovery(t *testing.T) {
	repo, s, run := absorbFixture(t)
	pending := singleJournal(run)
	run["partial_landed"] = pending
	Transition(absorbMap(absorbSlice(run, "a")["lease"]), "ABSORBED", "", nil)
	locks := absorbLocks(t, s)
	ok, release, err := RecoverLanding(repo, s, run, locks, "b")
	if err != nil {
		t.Fatalf("recover %#v", err)
	}
	release()
	if !ok || pending["first_failure"] != nil {
		t.Errorf("pending verdict not consumed %+v", pending)
	}
	saved, err := s.Run("job", true)
	if err != nil {
		t.Fatal(err)
	}
	b := absorbSlice(saved, "b")
	if absorbMap(b["lease"])["state"] != "ESCALATED" || b["reported"] != false || absorbMap(Latest(b)["failure_attribution"])["failure_class"] != "interaction_failure" {
		t.Errorf("settled %+v", b)
	}
	again, release, err := RecoverLanding(repo, s, saved, locks, "b")
	if err != nil {
		t.Fatal(err)
	}
	release()
	if again {
		t.Fatal("repeated publication")
	}
}

func TestAbsorbJournalFailures(t *testing.T) {
	repo, s, run := absorbFixture(t)
	locks := absorbLocks(t, s)
	p := singleJournal(run)
	a := absorbMap(absorbSlice(run, "a")["lease"])
	b := absorbMap(absorbSlice(run, "b")["lease"])
	run["pending_landing"], run["pending_f3_landing"] = p, p
	if _, _, err := RecoverLanding(repo, s, run, locks, "a"); err == nil {
		t.Fatal("competing journal")
	}
	run["pending_landing"] = nil
	p["lease_id"] = "missing"
	if _, _, err := RecoverLanding(repo, s, run, locks, ""); err == nil {
		t.Fatal("foreign row")
	}
	p["lease_id"] = a["lease_id"]
	if _, err := journalAttempt(run, "a", "missing"); err == nil {
		t.Error("wrong owner")
	}
	attempt := Latest(absorbSlice(run, "a"))
	attempt["pinned_oid"] = "moved"
	if _, _, err := RecoverLanding(repo, s, run, locks, "a"); err == nil {
		t.Fatal("candidate moved")
	}
	attempt["pinned_oid"] = a["candidate_oid"]
	if _, err := journalFailure(run, p, map[string]any{"slice_id": "a", "lease_id": a["lease_id"]}); err == nil {
		t.Error("failure in healthy prefix")
	}
	Transition(b, "ABORTED", "withdrawn", nil)
	if verdict, err := journalFailure(run, p, absorbMap(p["first_failure"])); err != nil || verdict != nil {
		t.Errorf("independent abort: %v %v", verdict, err)
	}
	run["pending_f3_landing"] = nil
	if _, _, err := RecoverLanding(repo, s, run, locks, "../x"); err == nil {
		t.Error("bad abort ID")
	}
	if _, err := recoverPublication(repo, s, run, p, nil, nil, nil); err == nil {
		t.Error("missing partial row")
	}
	run["partial_landed"] = p
	if _, _, err := RecoverLanding(repo, s, run, locks, "b"); err == nil {
		t.Error("wrong partial state")
	}
	Transition(a, "ABSORBED", "", nil)
	ok, release, err := RecoverLanding(repo, s, run, locks, "b")
	if err != nil {
		t.Fatal(err)
	}
	release()
	if ok || b["state"] != "ABORTED" {
		t.Error("reclaimed independent abort")
	}
}

func TestAbsorbSettlementClaim(t *testing.T) {
	repo, s, run := absorbFixture(t)
	pending := singleJournal(run)
	failure := absorbMap(pending["first_failure"])
	row := absorbMap(absorbSlice(run, "a")["lease"])
	refused := func(_ map[string]any, ids map[string]bool, persist bool) (*worktree.ScopeLease, error) {
		if !ids["a"] || !ids["b"] || !ids["drift"] || persist {
			t.Errorf("claim: %v %v", ids, persist)
		}
		return nil, os.ErrPermission
	}
	_, err := settleAbsorption(repo, s, run, pending, []map[string]any{row}, failure, refused, map[string]string{"drift": "id"})
	if !errors.Is(err, os.ErrPermission) || row["state"] != "ABSORBED" || Latest(absorbSlice(run, "a"))["join_verify"] == nil {
		t.Errorf("claim rejection %v %+v", err, row)
	}
	if _, err := settleAbsorption(repo, s, run, nil, nil, failure, nil, nil); err == nil {
		t.Error("stale failure accepted")
	}
}

func TestAbsorbJournalIntegrity(t *testing.T) {
	repo, s, run := absorbFixture(t)
	p := singleJournal(run)
	run["pending_f3_landing"] = p
	a, b := absorbMap(absorbSlice(run, "a")["lease"]), absorbMap(absorbSlice(run, "b")["lease"])
	fault := map[string]any{"slice_id": "b", "lease_id": "bad"}
	if _, err := recoverPublication(repo, s, run, p, []map[string]any{b}, nil, nil); err == nil {
		t.Error("foreign head accepted")
	}
	if _, err := recoverPublication(repo, s, run, p, []map[string]any{a}, fault, nil); err == nil {
		t.Error("foreign failure accepted")
	}
	run["instance_id"] = "wrong"
	if _, err := recoverPublication(repo, s, run, p, nil, nil, nil); err == nil {
		t.Error("stale instance accepted")
	}
	run["instance_id"] = a["instance_id"]
	if ok, err := recoverPublication(filepath.Join(repo, "missing"), s, run, p, []map[string]any{a}, nil, nil); ok || err == nil {
		t.Error("missing publication treated as settled")
	}
	p["mode"] = "absorb_group"
	p["anchor_lease"] = a
	run["publication_leases"] = []any{b}
	absorbSlice(run, "a")["lease"] = map[string]any{"slice_id": "a", "lease_id": a["lease_id"], "state": "UNKNOWN"}
	if _, err := recoverPublication(repo, s, run, p, nil, nil, nil); err == nil {
		t.Error("foreign reservations accepted")
	}
}

func TestAbsorbGroupedProof(t *testing.T) {
	repo, s, run := absorbFixture(t)
	a := absorbMap(absorbSlice(run, "a")["lease"])
	p := singleJournal(run)
	p["mode"] = "absorb_group"
	p["lease_ids"] = []any{a["lease_id"]}
	p["group_verifies"] = map[string]any{"a": p["verify"]}
	delete(p, "first_failure")
	delete(p, "lease_id")
	run["pending_f3_landing"] = p
	run["publication_leases"] = []any{}
	claim := func(_ map[string]any, ids map[string]bool, persist bool) (*worktree.ScopeLease, error) {
		if persist || !ids["a"] {
			t.Fatalf("claim %v %v", ids, persist)
		}
		lease, err := Projected(a)
		return &lease, err
	}
	receipt, err := settleAbsorption(repo, s, run, p, []map[string]any{a}, nil, claim, nil)
	if err != nil {
		t.Fatalf("publication: %#v", err)
	}
	if receipt["lease_id"] != a["lease_id"] || receipt["state"] != "ABSORBED" {
		t.Errorf("receipt %+v", receipt)
	}
	attempt := Latest(absorbSlice(run, "a"))
	if attempt["group_landed_oid"] != run["base_sha"] || absorbMap(attempt["join_verify"])["ok"] != true {
		t.Errorf("group proof %+v", attempt)
	}
}

func TestAbsorbCommittedPrefix(t *testing.T) {
	repo, s, run := absorbFixture(t)
	p := singleJournal(run)
	tip := run["base_sha"].(string)
	landed := gitTestLine(t, repo, "commit-tree", tip+"^{tree}", "-p", tip, "-m", "published")
	p["landed_oid"] = landed
	p["slice_heads"] = map[string]any{"a": landed}
	run["pending_f3_landing"] = p
	run["prepared_oid"] = landed
	target := run["target_ref"].(string)
	locks := absorbLocks(t, s)
	if err := Advance(repo, target, tip, landed, AdvanceOptions{RequireCheckout: true}); err != nil {
		t.Fatal(err)
	}
	ok, release, err := RecoverLanding(repo, s, run, locks, "b")
	if err != nil {
		t.Fatalf("recover published prefix: %#v", err)
	}
	defer release()
	if !ok || run["pending_f3_landing"] != nil || absorbMap(run["partial_landed"])["landed_oid"] != landed || absorbMap(absorbSlice(run, "a")["lease"])["state"] != "ABSORBED" || absorbMap(absorbSlice(run, "b")["lease"])["state"] != "ESCALATED" {
		t.Fatalf("recovery lost committed prefix or first failure: %+v", run)
	}
}
