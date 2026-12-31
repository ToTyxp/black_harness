package worktree_occ

import (
	"encoding/json"
	"maps"
	"os"
	"slices"
	"testing"
)

func groupJournalFixture() (run, pending map[string]any) {
	a := map[string]any{"lease_id": "L1", "instance_id": "I", "run_id": "run", "slice_id": "one", "branch": "feat/topic", "generation": 1, "state": "SUBMITTED", "write_scope": []string{"src/**"}}
	b := maps.Clone(a)
	b["lease_id"], b["slice_id"] = "L2", "two"
	unknown := maps.Clone(a)
	unknown["state"] = "UNKNOWN"
	pending = map[string]any{"mode": "absorb_group", "anchor_lease": a, "lease_ids": []string{"L1", "L2"}, "group_verifies": map[string]any{"one": map[string]any{}, "two": map[string]any{}}}
	items := map[string]any{"one": map[string]any{"lease": unknown}, "two": map[string]any{}}
	run = map[string]any{"run_id": "run", "instance_id": "I", "target_ref": "refs/heads/feat/topic", "slices": items, "pending_f3_landing": pending, "publication_leases": []any{b}}
	return
}

func TestAbsorbOwnedContract(t *testing.T) {
	data, err := os.ReadFile("../../tests/fixtures/occ_absorb_owned.json")
	if err != nil {
		t.Fatal(err)
	}
	var f struct {
		Cases []struct {
			IDs, Prefix []string
			Error       string
		}
	}
	if err := json.Unmarshal(data, &f); err != nil || len(f.Cases) == 0 {
		t.Fatal("bad fixture", err)
	}
	run, pending := groupJournalFixture()
	for _, c := range f.Cases {
		pending["lease_ids"] = c.IDs
		rows, err := PublicationPrefix(run, pending)
		if c.Error != "" {
			journalError(t, err, c.Error)
			continue
		}
		if err != nil || len(rows) != len(c.Prefix) {
			t.Fatalf("prefix %#v: %v", rows, err)
		}
		for i, row := range rows {
			if row["slice_id"] != c.Prefix[i] {
				t.Fatalf("prefix: %v", row)
			}
		}
	}
	pending["lease_ids"] = []any{"L1"}
	_, err = PublicationPrefix(run, pending)
	journalError(t, err, "LEASE_MISMATCH")
	pending["first_failure"] = map[string]any{"slice_id": "two", "lease_id": "L2"}
	pending["group_verifies"] = map[string]any{"one": map[string]any{}}
	if rows, err := PublicationPrefix(run, pending); err != nil || len(rows) != 1 || rows[0]["slice_id"] != "one" {
		t.Fatalf("failure in prefix %v %v", rows, err)
	}
	delete(run["slices"].(map[string]any)["one"].(map[string]any), "lease")
	if _, err := PublicationPrefix(run, pending); err == nil {
		t.Fatal("accepted missing anchor")
	}
}

func TestDurableLeaseOwner(t *testing.T) {
	_, state, _ := journalScenario(t)
	if _, _, _, err := LoadOwned(state, "absent", "one", "L"); err == nil {
		t.Fatal("missing run accepted")
	}
	row := map[string]any{"lease_id": "L", "instance_id": "I", "run_id": "run", "slice_id": "one", "branch": "feat/topic", "generation": 1, "state": "ACTIVE", "write_scope": []string{"src/**"}}
	item := map[string]any{"slice_id": "one", "generation": 1, "lease": row, "spec": map[string]any{"scope": map[string]any{"allowed": []string{"src/**"}}}}
	run := map[string]any{"run_id": "run", "instance_id": "I", "target_ref": "refs/heads/feat/topic", "slices": map[string]any{"one": item}}
	if err := state.SaveRun(run); err != nil {
		t.Fatal(err)
	}
	_, got, lease, err := LoadOwned(state, "run", "one", "L")
	if err != nil || got["generation"] != 1 || !slices.Equal(publicationIDs(lease["write_scope"]), []string{"src/**"}) {
		t.Fatalf("owner: %v %#v", lease, err)
	}
	_, _, _, err = LoadOwned(state, "run", "one", "wrong")
	journalError(t, err, "LEASE_MISMATCH")
	row["generation"] = 2
	if _, _, err = ownedLease(state, run, "one", "L"); err == nil {
		t.Fatal("accepted stale generation")
	}
}
