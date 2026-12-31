package worktree_occ

import (
	"reflect"
	"slices"
	"testing"
)

func TestOCCPendingLeases(t *testing.T) {
	source, err := ReadJSON("../../tests/fixtures/occpending.json")
	leaseOK(t, err)
	state := NewState(t.TempDir(), "workspace")
	run := leaseObject(source["run"])
	leaseOK(t, state.SaveRun(run))
	cases := leaseList(source["cases"])
	if len(cases) != 6 {
		t.Fatal("missing pending fixtures")
	}
	for _, entry := range cases {
		c := leaseObject(entry)
		journals, leases, err := PendingLeases(state, "refs/heads/topic", "I", leaseScope(c["wanted"]))
		leaseOK(t, err)
		if !slices.Equal(journals, leaseScope(c["journals"])) {
			t.Fatal(journals, c["journals"])
		}
		order := make([]any, len(leases))
		for i, lease := range leases {
			order[i] = []any{lease.LeaseID, string(lease.State)}
		}
		if !reflect.DeepEqual(order, c["order"]) {
			t.Fatalf("want %v got %v", c["order"], order)
		}
	}
	if _, rows, err := PendingLeases(state, "refs/heads/topic", "different", nil); err != nil || len(rows) != 0 {
		t.Fatal("matched wrong instance")
	}
}

func TestOCCPendingGroups(t *testing.T) {
	item := map[string]any{"rounds": []any{map[string]any{"group_lease_ids": []any{"first", "second"}}}}
	if !Unreported(item, map[string]any{"state": "ABSORBED"}) {
		t.Fatal("lost group receipt")
	}
	for _, row := range []map[string]any{{}, {"pending_landing": map[string]any{"other": true}}} {
		if pending, err := AbsorptionJournal(row); err != nil || pending != nil {
			t.Fatal(pending, err)
		}
	}
	if participants, err := journalParticipants(nil, nil); participants != nil || err != nil {
		t.Fatal(participants, err)
	}
	conflict := map[string]any{"run_id": "r", "pending_f3_landing": map[string]any{}, "pending_landing": map[string]any{}}
	_, err := AbsorptionJournal(conflict)
	leaseCode(t, err, "BAD_STATE_RECORD")
	s := NewState(t.TempDir(), "workspace")
	journal := map[string]any{"mode": "absorb_group"}
	lease := map[string]any{"lease_id": "L", "slice_id": "one", "state": "SUBMITTED"}
	run := map[string]any{"run_id": "r", "target_ref": "target", "instance_id": "I", "request": map[string]any{}, "pending_f3_landing": journal, "planned_slices": []string{"one", "other"}, "slices": map[string]any{}, "publication_leases": []any{lease}}
	query := func() error {
		leaseOK(t, s.SaveRun(run))
		journals, leases, err := PendingLeases(s, "target", "I", nil)
		if err == nil && (len(journals) != 1 || len(leases) != 1 || leases[0].LeaseID != "L") {
			t.Fatal("missing group", journals, leases)
		}
		return err
	}
	leaseOK(t, query())
	journal["anchor_lease"] = lease
	leaseCode(t, query(), "LEASE_MISMATCH")
	delete(journal, "anchor_lease")
	lease["generation"] = "bad"
	if err := query(); err == nil {
		t.Fatal("invalid generation")
	}
	run["pending_landing"] = map[string]any{}
	leaseCode(t, query(), "BAD_STATE_RECORD")
	_, _, err = pendingFromRuns([]map[string]any{run}, "target", "I", nil)
	leaseCode(t, err, "BAD_STATE_RECORD")
}
