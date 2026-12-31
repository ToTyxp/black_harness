package worktree_occ

import (
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

func TestGCOwnerContract(t *testing.T) {
	var frozen struct {
		Cases []struct {
			State        worktree.DelegationState
			Parent, Keep bool
			Takeover     *string
		}
	}
	readGCFixture(t, "occgcowners", &frozen)
	if len(frozen.Cases) == 0 {
		t.Fatal("missing cases")
	}
	for _, c := range frozen.Cases {
		lease := worktree.DelegationLease{State: c.State, ParentInstanceID: "p", TakeoverOID: c.Takeover}
		if got := gcKeepDelegation(lease, map[string]bool{"p": c.Parent}); got != c.Keep {
			t.Errorf("%+v: keep=%v", c, got)
		}
	}
}

func gcRun(rid, instance, ref string) map[string]any {
	return map[string]any{"run_id": rid, "instance_id": instance, "target_ref": ref, "slices": map[string]any{}}
}

func TestGCTargetOwnership(t *testing.T) {
	repo, tip := cowRepo(t, "main", "committed")
	s := gcTestState(t)
	w, err := gcOwners(repo, s, nil, nil)
	cowOK(t, err)
	cowExistence(t, s.Root, false)
	if !w.targets[vocab.MainRef] || w.main != tip || len(w.active) > 0 {
		t.Fatal(w)
	}
	d, err := s.Subdir(vocab.MergesSubdir, true)
	cowOK(t, err)
	rec := filepath.Join(d, "sealed.json")
	cowOK(t, WriteJSON(rec, map[string]any{"instance_id": "sealed"}))
	if _, err := gcOwners(repo, s, nil, nil); err == nil {
		t.Fatal("malformed receipt accepted")
	}
	cowOK(t, WriteJSON(rec, map[string]any{"instance_id": "sealed", "target_ref": "refs/heads/test", "main_after": strings.Repeat("f", len(tip))}))
	if _, err := gcOwners(repo, s, nil, nil); err == nil {
		t.Fatal("missing commit accepted as ancestor")
	}
	const target = "refs/heads/delivery"
	merged := map[string]any{"instance_id": "sealed", "main_after": tip, "target_ref": target, "verified_sha": tip, "run_ids": []any{"batch"}}
	cowOK(t, WriteJSON(filepath.Join(d, "sealed.json"), merged))
	cowOK(t, WriteJSON(filepath.Join(d, ".active.pending"), map[string]any{"instance_id": "pending", "main_after": tip, "target_ref": target}))
	safe := gcRun("batch", "sealed", target)
	safe["merged_verified_sha"] = tip
	safe["child_wt"] = "/past"
	open := gcRun("open", "open", target)
	open["slices"] = map[string]any{"a": map[string]any{"lease": map[string]any{"state": "UNKNOWN"}}}
	runs := []map[string]any{safe, open, gcRun("other", "locked", target), gcRun("in-use", "current", vocab.MainRef)}
	w, err = gcOwners(repo, s, runs, map[string]bool{"other": true})
	cowOK(t, err)
	if !w.active["current"] || !w.active["locked"] || !w.active["open"] || !w.active["pending"] || w.active["sealed"] {
		t.Fatal(w.active)
	}
	if got := w.history(s, runs); !slices.Contains(got, "/past") || !slices.Contains(got, ChildPath(s, target)) {
		t.Fatal(got)
	}
	safe["merged_verified_sha"] = "other"
	if !w.protectRun(safe, w.merged["sealed"]) {
		t.Fatal("lost proof mismatch")
	}
	w.snapshots = []worktree.BranchInstanceSnapshot{{TargetRef: vocab.MainRef, InstanceID: "parent"}}
	w.delegations = []worktree.DelegationLease{{State: worktree.DelegationActive, ParentInstanceID: "p", ChildInstanceID: "c"}}
	cowOK(t, w.markActive(nil, nil))
	if !w.active["parent"] || !w.active["p"] || !w.active["c"] {
		t.Fatal(w.active)
	}
	unbound := vocab.MainRef + vocab.DelegationBranchSep + "draft"
	if got := w.unbound([]WorktreeEntry{{Branch: unbound}, {Branch: vocab.MainRef}}); len(got) != 1 || !got[unbound] {
		t.Fatal(got)
	}
	w.merged["deputy"] = map[string]any{"parent_instance_id": "sealed"}
	w.merged["other"] = map[string]any{"parent_instance_id": "deputy"}
	if selected := w.selection([]string{"sealed"}); !selected["sealed"] || !selected["deputy"] || selected["other"] {
		t.Fatal(selected)
	}
}

func TestGCBulkMerges(t *testing.T) {
	repo, tip := cowRepo(t, "main", "base")
	s := gcTestState(t)
	d, err := s.Subdir(vocab.MergesSubdir, true)
	cowOK(t, err)
	for _, id := range []string{"a", "b", "c", "d", "x"} {
		oid := tip
		if id == "x" {
			oid = strings.Repeat("f", len(tip))
		}
		cowOK(t, WriteJSON(filepath.Join(d, id+".json"), map[string]any{"instance_id": id, "main_after": oid, "target_ref": "refs/heads/" + id}))
	}
	view, err := gcOwners(repo, s, nil, nil)
	cowOK(t, err)
	if len(view.merged) != 4 || !view.active["x"] {
		t.Fatalf("bulk result %+v", view)
	}
	missing := filepath.Join(repo, "absent")
	if err := view.classifyMerges(missing); err == nil {
		t.Fatal("ignored bulk Git failure")
	}
	view.receipts = map[string]map[string]any{"x": {"main_after": tip}}
	if err := view.classifyMerges(missing); err == nil {
		t.Fatal("ignored single Git failure")
	}
}

func TestGCOwnershipFailures(t *testing.T) {
	s := gcTestState(t)
	writeGCFile(t, s.Root, "bad")
	if _, err := gcPending(s); err == nil {
		t.Fatal("bad state path")
	}
	cowOK(t, os.Remove(s.Root))
	d, err := s.Subdir(vocab.MergesSubdir, true)
	cowOK(t, err)
	cowOK(t, os.Chmod(d, 0))
	_, err = gcPending(s)
	cowOK(t, os.Chmod(d, 0700))
	if err == nil {
		t.Fatal("unreadable merges accepted")
	}
	writeGCFile(t, filepath.Join(d, ".x.pending"), "{")
	if _, err := gcPending(s); err == nil {
		t.Fatal("invalid pending merge")
	}
	if _, err := gcOwners(filepath.Join(s.Common, "absent"), s, nil, nil); err == nil {
		t.Fatal("unavailable ownership treated as empty")
	}
	view := gcOwnership{active: map[string]bool{}}
	bad := gcRun("r", "id", vocab.MainRef)
	bad["slices"] = map[string]any{"x": map[string]any{"lease": map[string]any{"state": "UNKNOWN", "generation": "invalid"}}}
	if err := view.markActive([]map[string]any{bad}, nil); err == nil {
		t.Fatal("invalid open lease accepted")
	}
}
