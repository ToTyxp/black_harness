package worktree_occ

import (
	"os"
	"path/filepath"
	"strings"
	"testing"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

func TestGCBranchContract(t *testing.T) {
	var sample struct {
		Cases []struct {
			Parent       string
			Active, Keep bool
		}
	}
	readGCFixture(t, "occgcbranches", &sample)
	if len(sample.Cases) < 2 {
		t.Fatal("missing cases")
	}
	repo, head := cowRepo(t, "main", "recheck")
	s := gcTestState(t)
	d, err := s.Subdir(vocab.MergesSubdir, true)
	cowOK(t, err)
	file := filepath.Join(d, ".published.pending")
	for _, c := range sample.Cases {
		if c.Active {
			cowOK(t, WriteJSON(file, map[string]any{"main_after": head, "target_ref": "refs/heads/feat/example", "instance_id": c.Parent}))
		} else {
			cowOK(t, os.Remove(file))
		}
		keep, err := gcKeepBranch(repo, s)(worktree.DelegationLease{State: worktree.DelegationEscalated, ParentInstanceID: c.Parent}, false)
		if err != nil || keep != c.Keep {
			t.Fatalf("lease %+v keep=%t %v", c, keep, err)
		}
	}
	cowOK(t, newGCReport().collectBranches(repo, s, true))
}

func TestGCDiscoveryRecheck(t *testing.T) {
	repo, tip := cowRepo(t, "main", "recheck")
	s := gcTestState(t)
	keep := gcKeepBranch(repo, s)
	lease := worktree.DelegationLease{State: worktree.DelegationEscalated, ParentInstanceID: "p"}
	if ok, err := keep(lease, false); err != nil || ok {
		t.Fatalf("before %t %v", ok, err)
	}
	dir, err := s.Subdir(vocab.MergesSubdir, true)
	cowOK(t, err)
	pending := filepath.Join(dir, ".new.pending")
	row := map[string]any{"instance_id": "p", "main_before": tip, "main_after": tip, "verified_sha": tip, "run_ids": []any{}, "target_ref": "refs/heads/feat/test"}
	cowOK(t, WriteJSON(pending, row))
	if ok, err := keep(lease, false); err != nil || ok {
		t.Fatalf("did not reuse discovery %t %v", ok, err)
	}
	if ok, err := keep(lease, true); err != nil || !ok {
		t.Fatalf("stale discovery %t %v", ok, err)
	}
	if ok, err := keep(worktree.DelegationLease{State: worktree.DelegationActive}, false); err != nil || !ok {
		t.Fatal("active delegation lost")
	}
	targets, err := gcPendingTargets(repo, s, true)
	if err != nil || !targets[vocab.MainRef] || !targets["refs/heads/feat/test"] {
		t.Fatalf("missing pending protection %v %v", targets, err)
	}
	if _, err := gcPendingTargets(filepath.Join(repo, "missing"), s, true); err == nil {
		t.Fatal("missing repository ignored")
	}
	cowCommit(t, repo, "different")
	row["main_after"] = strings.Repeat("f", len(tip))
	row["verified_sha"] = row["main_after"]
	cowOK(t, WriteJSON(pending, row))
	if _, err := gcPendingTargets(repo, s, true); err == nil {
		t.Fatal("bad merge accepted")
	}
	row["main_after"] = cowGit(t, repo, "-c", "user.name=test", "-c", "user.email=x@example.invalid", "commit-tree", "HEAD^{tree}", "-p", tip, "-m", "orphan")
	row["verified_sha"] = row["main_after"]
	cowOK(t, WriteJSON(pending, row))
	targets, err = gcPendingTargets(repo, s, true)
	if err != nil || len(targets) != 0 {
		t.Fatalf("stale journal %v %v", targets, err)
	}
}

func TestGCBranchRegistration(t *testing.T) {
	s := gcTestState(t)
	d, err := s.Subdir(vocab.DelegationBranchesSubdir, true)
	cowOK(t, err)
	p := filepath.Join(d, "d.pending")
	id := DelegationID("inst_child")
	writeGCFile(t, p, "{}")
	if path, err := gcPendingRegistration(s); err != nil || path != "" {
		t.Fatalf("empty journal %s %v", path, err)
	}
	cowOK(t, WriteJSON(p, map[string]any{"delegation_id": id}))
	if path, err := gcPendingRegistration(s); err != nil || path != "" {
		t.Fatalf("missing registration %s %v", path, err)
	}
	writeGCFile(t, filepath.Join(s.Root, vocab.DelegationsSubdir, id+".json"), "{}")
	out := newGCReport()
	cowOK(t, out.collectBranches("unused", s, true))
	if len(out["warnings"].([]any)) != 1 {
		t.Fatal("lost pending warning")
	}
	writeGCFile(t, p, "bad")
	if out.collectBranches("unused", s, true) == nil {
		t.Fatal("bad pending file ignored")
	}
	cowOK(t, WriteJSON(p, map[string]any{"delegation_id": "bad/id"}))
	if _, err := gcPendingRegistration(s); err == nil {
		t.Fatal("bad delegation id ignored")
	}
}

func TestGCBranchFailures(t *testing.T) {
	s := gcTestState(t)
	writeGCFile(t, s.Root, "bad root")
	if newGCReport().collectBranches("unused", s, false) == nil {
		t.Fatal("bad state root ignored")
	}
	if _, err := gcPendingRegistration(s); err == nil {
		t.Fatal("bad delegation root ignored")
	}
	if _, err := gcKeepBranch("unused", s)(worktree.DelegationLease{State: worktree.DelegationEscalated}, true); err == nil {
		t.Fatal("discovery failure ignored")
	}
	s = gcTestState(t)
	writeGCFile(t, filepath.Join(s.Root, vocab.SliceLocksSubdir), "bad directory")
	if _, err := gcActive("unused", s); err == nil {
		t.Fatal("bad lock directory ignored")
	}
	for _, name := range []string{vocab.MergesSubdir, vocab.DelegationBranchesSubdir} {
		dir, err := s.Subdir(name, true)
		cowOK(t, err)
		cowOK(t, os.Chmod(dir, 0))
		err = newGCReport().collectBranches("unused", s, true)
		cowOK(t, os.Chmod(dir, 0700))
		if err == nil {
			t.Fatal("failed scan ignored")
		}
	}
	p := filepath.Join(s.Root, vocab.MergesSubdir, ".x.pending")
	writeGCFile(t, p, "{}")
	if ts, err := gcPendingTargets("unused", s, false); err != nil || len(ts) != 0 {
		t.Fatal("empty pending")
	}
	writeGCFile(t, p, "bad")
	if _, err := gcPendingTargets("unused", s, false); err == nil {
		t.Fatal("invalid pending")
	}
	cowOK(t, os.Mkdir(filepath.Join(s.Root, vocab.PolicyLockFile), 0700))
	if _, err := gcPendingTargets("unused", s, true); err == nil {
		t.Fatal("ignored policy lock failure")
	}
}
