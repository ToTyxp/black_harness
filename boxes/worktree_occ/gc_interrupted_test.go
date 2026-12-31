package worktree_occ

import (
	"slices"
	"testing"
)

func gcInterruptedInput(t *testing.T) (string, map[string]any, map[string]any, map[string]any) {
	t.Helper()
	repo, run, item, last := interruptedCandidate(t)
	run["instance_id"] = "inst"
	run["target_ref"] = "refs/heads/feat/plan"
	run["slices"] = map[string]any{"one": item}
	item["spec_version"] = 1
	last["ended_at"] = "done"
	last["spec_version"] = 1
	last["budget"] = map[string]any{"attempt_id": "trial"}
	lease := NewLease(run, item, "request", "trial", nil)
	lease["state"] = "ABORTED"
	item["lease"] = lease
	last["lease_id"] = lease["lease_id"]
	cowOK(t, PublishRef(repo, ImportedRef("batch", "one"), last["pinned_oid"].(string)))
	return repo, run, item, last
}

func TestGCInterrupted(t *testing.T) {
	var sample struct {
		Cases []struct{ SameOwner, Dispose bool }
	}
	readGCFixture(t, "occgcinterrupted", &sample)
	if len(sample.Cases) == 0 {
		t.Fatal("missing cases")
	}
	for _, tc := range sample.Cases {
		repo, run, _, last := gcInterruptedInput(t)
		ref := ImportedRef("batch", "one")
		oid := last["pinned_oid"].(string)
		if !tc.SameOwner {
			last["lease_id"] = "other"
		}
		v := gcOwnership{}
		runs := []map[string]any{run}
		p, err := v.gcPlan(runs, nil)
		cowOK(t, err)
		out := newGCReport()
		out.inspectInterrupted(repo, runs, p)
		if slices.Contains(p.owners[ref].expected, oid) != tc.Dispose {
			t.Fatal(p.owners[ref])
		}
		if (len(out["warnings"].([]any)) != 0) == tc.Dispose {
			t.Fatal(out)
		}
		cowOK(t, out.collectRefs(repo, p.owners, nil, nil, true))
		if got, err := RefOID(repo, ref); err != nil || (got == "") != tc.Dispose {
			t.Fatalf("lost ownership %q %v", got, err)
		}
	}
}

func TestGCRejectedAttempt(t *testing.T) {
	repo, run, item, last := gcInterruptedInput(t)
	out := newGCReport()
	runs := []map[string]any{run}
	p := gcPlan{owners: map[string]gcRefOwner{}}
	out.inspectInterrupted(repo, runs, p)
	if len(p.owners) != 0 {
		t.Fatal("unselected run included")
	}
	ref := ImportedRef("batch", "one")
	p.owners[ref] = gcRefOwner{instance: "inst", disposed: true}
	last["owner_pid"] = 123
	out.inspectInterrupted(repo, runs, p)
	if len(p.owners[ref].expected) != 0 {
		t.Fatal("owned job removed")
	}
	delete(last, "owner_pid")
	last["budget"] = map[string]any{"attempt_id": "mismatch"}
	if _, err := gcProveImport(repo, run, item, last); err == nil {
		t.Fatal("stale attempt accepted")
	}
	out.inspectInterrupted(repo, runs, p)
	if len(out["warnings"].([]any)) != 1 || len(p.owners[ref].expected) != 0 {
		t.Fatal("unproved export accepted")
	}
}
