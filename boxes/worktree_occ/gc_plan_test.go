package worktree_occ

import (
	"errors"
	"os"
	"path/filepath"
	"testing"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

func gcPlanInput(t *testing.T) (string, *State, gcOwnership, []map[string]any) {
	t.Helper()
	repo, tip := cowRepo(t, "main", "first")
	state := gcTestState(t)
	run, path := gcTestRun(t, state, "done")
	run["merged_verified_sha"] = tip
	cowOK(t, WriteJSON(path, run))
	other, _ := gcTestRun(t, state, "other")
	d, err := state.Subdir(vocab.MergesSubdir, true)
	cowOK(t, err)
	record := map[string]any{"target_ref": run["target_ref"], "instance_id": run["instance_id"], "verified_sha": tip, "main_after": tip, "run_ids": []any{"done"}, "slice_dispositions": map[string]any{"done": map[string]any{"s": "engine_landed"}}}
	cowOK(t, WriteJSON(filepath.Join(d, "merged.json"), record))
	runs := []map[string]any{run, other}
	view, err := gcOwners(repo, state, runs, nil)
	cowOK(t, err)
	return repo, state, view, runs
}

func TestGCPlanContract(t *testing.T) {
	var sample struct {
		Cases []struct{ MainMoved, Allow bool }
	}
	readGCFixture(t, "occgcplan", &sample)
	if len(sample.Cases) == 0 {
		t.Fatal("missing collection cases")
	}
	for _, c := range sample.Cases {
		repo, state, v, runs := gcPlanInput(t)
		p, err := v.gcPlan(runs, []string{"inst_done"})
		cowOK(t, err)
		if c.MainMoved {
			cowCommit(t, repo, "next")
		}
		cowOK(t, p.recheck(repo, state, v))
		if p.settled["done"] != c.Allow || p.owners[StagedRef("done", "s")].disposed != c.Allow || p.sealed(v)["inst_done"] != c.Allow {
			t.Fatalf("%+v: %+v", c, p)
		}
		if p.settled["other"] || !p.known["other"] {
			t.Fatal("wrong target filter")
		}
	}
}

func TestGCPlanDrift(t *testing.T) {
	repo, s, v, runs := gcPlanInput(t)
	p, err := v.gcPlan(runs, nil)
	cowOK(t, err)
	receipt := filepath.Join(s.Root, vocab.MergesSubdir)
	writeGCFile(t, filepath.Join(receipt, ".new.pending"), `{"instance_id":"inst_done"}`)
	cowOK(t, WriteJSON(filepath.Join(receipt, "merged.json"), map[string]any{"instance_id": "inst_done", "target_ref": "refs/heads/a", "main_after": v.main}))
	cowOK(t, p.recheck(repo, s, v))
	if p.settled["done"] || p.cleared["inst_done"] || p.owners[PreparedRef(runs[0])].disposed {
		t.Fatal("stale ownership survived")
	}
	if err := p.recheck(filepath.Join(repo, "absent"), s, v); err == nil {
		t.Fatal("missing repository")
	}
}

func TestGCPlanArchives(t *testing.T) {
	_, s, v, runs := gcPlanInput(t)
	ref := "refs/heads/deputy"
	v.pending = map[string]map[string]any{".merge.pending": {"instance_id": "pending", "main_after": "tip"}}
	v.delegations = []worktree.DelegationLease{{State: worktree.DelegationActive, ChildInstanceID: "dep", FrozenDraftSHA: &ref}}
	p, err := v.gcPlan(runs, nil)
	cowOK(t, err)
	out := newGCReport()
	if !p.archiveEligible(out, p.sealed(v))["inst_done"] || p.owners[DraftRef(v.delegations[0])].disposed {
		t.Fatal(p)
	}
	out.add("refs", map[string]any{"ref": StagedRef("done", "s"), "reclaimable": false})
	if p.archiveEligible(out, p.sealed(v))["inst_done"] {
		t.Fatal("archiving retained ref")
	}
	root := filepath.Join(s.WorkspaceRoot, "done")
	archive := filepath.Join(root, ".recast-old")
	cowOK(t, os.MkdirAll(archive, 0700))
	cowOK(t, out.collectRecasts(s, runs, p, v, false))
	cowExistence(t, archive, true)
	for _, mode := range []os.FileMode{0, 0500} {
		cowOK(t, os.Chmod(root, mode))
		err = out.collectRecasts(s, runs, p, v, true)
		cowOK(t, os.Chmod(root, 0700))
		if err == nil {
			t.Fatalf("ignored archive error %v", mode)
		}
	}
	cowOK(t, out.collectRecasts(s, runs, p, v, true))
	cowExistence(t, archive, false)
	runs[0]["run_id"] = "../bad"
	if _, err := v.gcPlan(runs, nil); err == nil {
		t.Fatal("invalid id accepted")
	}
	runs[0]["run_id"] = "done"
	runs[0]["slices"] = map[string]any{"s": map[string]any{"slice_id": "other"}}
	if _, err := v.gcPlan(runs, nil); err == nil {
		t.Fatal("bad slice accepted")
	}
}

func TestGCRecheckBrokenIdentities(t *testing.T) {
	repo, s, v, runs := gcPlanInput(t)
	p, err := v.gcPlan(runs, nil)
	cowOK(t, err)
	const ref = "refs/bbx/retain"
	cowOK(t, PublishRef(repo, ref, v.main))
	for _, tc := range []struct{ dir, name, code string }{
		{vocab.MergesSubdir, ".unknown.pending", "MERGE_RECORD_CONFLICT"},
		{vocab.MergesSubdir, "unknown.json", "MERGE_RECORD_CONFLICT"},
		{vocab.RunLocksSubdir, "unknown.json", "RUN_CHANGED"},
	} {
		path := filepath.Join(s.Root, tc.dir, tc.name)
		for _, value := range []any{nil, "", 23} {
			row := map[string]any{"target_ref": "refs/heads/unknown", "main_after": v.main, "run_id": "unknown", "slices": map[string]any{}}
			if value != nil {
				row["instance_id"] = value
			}
			cowOK(t, WriteJSON(path, row))
			var domain *vocab.BbxError
			err := newGCReport().collectInventory(repo, s, s.Locks(), v, p, runs, nil, true)
			if !errors.As(err, &domain) || domain.Code != tc.code {
				t.Fatalf("bad identity %v in %s: %v", value, tc.name, err)
			}
			if got, err := RefOID(repo, ref); err != nil || got != v.main {
				t.Fatalf("removed unrelated ref: %s %v", got, err)
			}
		}
		cowOK(t, os.Remove(path))
	}
	writeGCFile(t, filepath.Join(s.Root, vocab.MergesSubdir, "corrupt.json"), "{")
	if _, err := gcReceipts(s); err == nil {
		t.Fatal("corrupt receipt ignored")
	}
	cowOK(t, WriteJSON(filepath.Join(s.Root, vocab.RunLocksSubdir, "broken.json"), map[string]any{"run_id": "broken", "instance_id": "instance", "target_ref": vocab.MainRef, "slices": map[string]any{"x": false}}))
	if _, err := gcRuns(s); err == nil {
		t.Fatal("corrupt slice record accepted")
	}
}
