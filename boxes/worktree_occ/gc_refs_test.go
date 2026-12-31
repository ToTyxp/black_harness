package worktree_occ

import (
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"

	"bbx-go/vocab"
)

func TestGCRefBuckets(t *testing.T) {
	repo, head := cowRepo(t, "main", "ref fixture")
	tree := cowGit(t, repo, "rev-parse", "HEAD^{tree}")
	lost := cowGit(t, repo, "-c", "user.name=test", "-c", "user.email=x@example.invalid", "commit-tree", tree, "-m", "orphan")
	var frozen struct {
		Cases []struct{ Ref, Bucket string }
	}
	readGCFixture(t, "occgcrefs", &frozen)
	want := map[string]string{}
	for _, tc := range frozen.Cases {
		oid := head
		if tc.Ref == "refs/bbx/lost" {
			oid = lost
		}
		cowOK(t, PublishRef(repo, tc.Ref, oid))
		want[tc.Ref] = tc.Bucket
	}
	owners := map[string]gcRefOwner{
		"refs/bbx/live":   {"current", []string{head}, false},
		"refs/bbx/staged": {"done", []string{head}, true},
	}
	preview := newGCReport()
	cowOK(t, preview.collectRefs(repo, owners, nil, nil, false))
	for _, row := range preview["refs"].([]any) {
		m := row.(map[string]any)
		ref := m["ref"].(string)
		if m["bucket"] != want[ref] || m["reclaimable"] != (want[ref] != "active") {
			t.Errorf("wrong classification: %v", m)
		}
		delete(want, ref)
	}
	if len(want) != 0 || len(preview["removed_refs"].([]string)) != 0 {
		t.Fatal(preview)
	}
	for k, n := range preview["orphan_ref_buckets"].(map[string]int) {
		if n != 1 {
			t.Errorf("%s count = %d", k, n)
		}
	}
	target := newGCReport()
	cowOK(t, target.collectRefs(repo, owners, map[string]bool{"done": true}, nil, true))
	if !slices.Equal(target["removed_refs"].([]string), []string{"refs/bbx/staged"}) || len(target["refs"].([]any)) != 1 {
		t.Fatal(target)
	}
	cowGit(t, repo, "symbolic-ref", "refs/bbx/symbolic", vocab.MainRef)
	cowOK(t, PublishRef(repo, "refs/bbx/drafts/reserved", head))
	out := newGCReport()
	cowOK(t, out.collectRefs(repo, owners, nil, map[string]bool{head: true}, true))
	if !slices.Equal(out["removed_refs"].([]string), []string{"refs/bbx/lost", "refs/bbx/reachable"}) {
		t.Fatal(out)
	}
	for _, ref := range []string{"refs/bbx/live", "refs/bbx/symbolic", "refs/bbx/drafts/reserved", vocab.MainRef} {
		if got := cowGit(t, repo, "rev-parse", ref); got != head {
			t.Errorf("%s: got %s", ref, got)
		}
	}
}

func TestGCCompareAndDelete(t *testing.T) {
	repo, head := cowRepo(t, "main", "first")
	ref := "refs/bbx/current"
	newTip := cowCommit(t, repo, "second")
	cowOK(t, PublishRef(repo, ref, newTip))
	out := newGCReport()
	if out.removeRef(repo, ref, head) == nil || len(out["removed_refs"].([]string)) != 0 {
		t.Fatal("lost compare-and-delete conflict")
	}
	if got := cowGit(t, repo, "rev-parse", ref); got != newTip {
		t.Fatal("moved ref deleted")
	}
	missing := filepath.Join(repo, "absent")
	if out.collectRefs(missing, nil, nil, nil, true) == nil {
		t.Fatal("ignored missing repository")
	}
	// A ref retained by another process must remain if a .lock file is busy.
	lock := filepath.Join(repo, ".git", filepath.FromSlash(ref)+".lock")
	cowOK(t, os.WriteFile(lock, nil, 0600))
	if out.collectRefs(repo, nil, nil, nil, true) == nil {
		t.Fatal("ignored update-ref failure")
	}
	cowOK(t, os.Remove(lock))
	if got := cowGit(t, repo, "rev-parse", ref); got != newTip {
		t.Fatal("locked ref removed")
	}
	// An unresolved branch makes reachability unknown. Never reclaim based
	// on an incomplete traversal.
	broken := filepath.Join(repo, ".git", "refs", "heads", "broken")
	cowOK(t, os.WriteFile(broken, []byte(strings.Repeat("f", len(head))+"\n"), 0600))
	if out.collectRefs(repo, nil, nil, nil, true) == nil {
		t.Fatal("ignored reachability failure")
	}
	if got := cowGit(t, repo, "rev-parse", ref); got != newTip {
		t.Fatal("orphan removed after failed traversal")
	}
}
