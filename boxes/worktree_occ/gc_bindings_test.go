package worktree_occ

import (
	"os"
	"path/filepath"
	"testing"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

func TestGCSealedDelegationContract(t *testing.T) {
	var tc struct {
		Cases []struct{ Parent, Child, Closed, Cold bool }
	}
	readGCFixture(t, "occgcbindings", &tc)
	if len(tc.Cases) == 0 {
		t.Fatal("missing archive cases")
	}
	for _, sample := range tc.Cases {
		s := gcTestState(t)
		id := DelegationID("inst_test")
		lease := worktree.DelegationLease{DelegationID: id, ParentInstanceID: "p", ChildInstanceID: "c", State: worktree.DelegationActive}
		if sample.Closed {
			lease.State = worktree.DelegationAbsorbed
		}
		sealed := map[string]bool{"p": sample.Parent, "c": sample.Child}
		dir, err := s.Subdir(vocab.DelegationsSubdir, true)
		cowOK(t, err)
		file := filepath.Join(dir, id+".json")
		writeGCFile(t, file, "{}")
		v := gcOwnership{delegations: []worktree.DelegationLease{lease}}
		cowOK(t, gcArchiveDelegations(s, v, sealed))
		cowOK(t, gcArchiveDelegations(s, v, sealed))
		cold, err := s.Archive(vocab.DelegationsSubdir, false)
		cowOK(t, err)
		cowExistence(t, file, !sample.Cold)
		cowExistence(t, filepath.Join(cold, id+".json"), sample.Cold)
	}
}

func TestGCImmutableBinding(t *testing.T) {
	s := gcTestState(t)
	id := DelegationID("inst_child")
	sha := vocab.CommitOID("frozen")
	b := worktree.BranchInstanceSnapshot{TargetRef: "refs/heads/feat/add--dep-test", MergedVerifiedSHA: &sha, Contract: worktree.BranchContract{DelegationID: &id}}
	snaps := []worktree.BranchInstanceSnapshot{b, {}}
	settled := map[string]bool{id: true}
	path, err := InstancePath(s, string(b.TargetRef), true)
	cowOK(t, err)
	writeGCFile(t, path, "sealed")
	cowOK(t, gcArchiveBindings(s, snaps, settled))
	cowOK(t, gcArchiveBindings(s, snaps, settled))
	cold, err := s.Archive(vocab.DelegationBranchesSubdir, false)
	cowOK(t, err)
	marker := filepath.Join(cold, filepath.Base(path))
	if same, err := ArchivedBinding(path, marker); err != nil || !same {
		t.Fatal("immutable binding missing")
	}
	cowOK(t, os.Remove(path))
	writeGCFile(t, path, "new")
	cowOK(t, gcArchiveBindings(s, nil, nil))
	cowExistence(t, marker, false)
	if data, err := os.ReadFile(path); err != nil || string(data) != "new" {
		t.Fatal("new registration affected")
	}
	cowOK(t, os.Remove(path))
	if err := gcArchiveBindings(s, snaps, settled); err == nil {
		t.Fatal("missing immutable binding")
	}
}

func TestGCBindingFailures(t *testing.T) {
	s := gcTestState(t)
	writeGCFile(t, s.Root, "broken root")
	if gcArchiveDelegations(s, gcOwnership{}, nil) == nil || gcArchiveBindings(s, nil, nil) == nil {
		t.Fatal("invalid root accepted")
	}
	s = gcTestState(t)
	id := DelegationID("inst_d")
	v := gcOwnership{delegations: []worktree.DelegationLease{{ParentInstanceID: "p", ChildInstanceID: "d", State: worktree.DelegationAborted, DelegationID: id}}}
	sealed := map[string]bool{"p": true, "d": true}
	writeGCFile(t, filepath.Join(s.Root, vocab.ArchiveSubdir), "bad archive")
	if gcArchiveDelegations(s, v, sealed) == nil {
		t.Fatal("bad delegation archive")
	}
	hot, err := s.Subdir(vocab.DelegationsSubdir, true)
	cowOK(t, err)
	writeGCFile(t, filepath.Join(hot, id+".json"), "{}")
	if gcArchiveDelegations(s, v, sealed) == nil {
		t.Fatal("failed archive move")
	}
	s = gcTestState(t)
	dir, err := s.Archive(vocab.DelegationBranchesSubdir, true)
	cowOK(t, err)
	writeGCFile(t, filepath.Join(dir, "stale.json"), "{}")
	for _, mode := range []os.FileMode{0, 0500} {
		cowOK(t, os.Chmod(dir, mode))
		err = gcArchiveBindings(s, nil, nil)
		cowOK(t, os.Chmod(dir, 0700))
		if err == nil {
			t.Fatalf("unreported archive failure mode %v", mode)
		}
	}
	s = gcTestState(t)
	cowOK(t, os.Mkdir(s.Root, 0700))
	cowOK(t, os.Chmod(s.Root, 0500))
	sha := vocab.CommitOID("sha")
	snaps := []worktree.BranchInstanceSnapshot{{TargetRef: "refs/heads/feat/a--dep-d", MergedVerifiedSHA: &sha, Contract: worktree.BranchContract{DelegationID: &id}}}
	err = gcArchiveBindings(s, snaps, map[string]bool{id: true})
	cowOK(t, os.Chmod(s.Root, 0700))
	if err == nil {
		t.Fatal("missing archive directory")
	}
}
