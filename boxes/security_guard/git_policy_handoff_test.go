package securityguard

import (
	"os"
	"slices"
	"testing"

	"bbx-go/contracts/primitives/runtimeenv"
	"bbx-go/vocab"
)

func TestBranchGitHandoff(t *testing.T) {
	dir := newGitBranches(t)
	before := invokeFixtureGit(t, dir, "rev-parse", "HEAD")
	objects := invokeFixtureGit(t, dir, "count-objects", "-v")
	paths, err := gitMergeChangedPaths(dir, []string{"main"}, vocab.MainRef, nil)
	if err != nil || !slices.Contains(paths, "topic") {
		t.Fatal(paths, err)
	}
	ctx := BranchCommand{Boundary: dir, Mode: "child_wt", BaseRef: vocab.MainRef, Scope: BranchWriteScope{Protect: []string{"topic"}}}
	if reason, err := BranchGitDenial(parsedMerge(t, "git merge main", dir), ctx); reason == "" || err != nil {
		t.Fatal(reason, err)
	}
	if invokeFixtureGit(t, dir, "rev-parse", "HEAD") != before || invokeFixtureGit(t, dir, "count-objects", "-v") != objects {
		t.Fatal("merge inspection changed repository")
	}
	cache, err := runtimeenv.ResolveCacheDir("bbx-guard", nil)
	if err != nil {
		t.Fatal(err)
	}
	if entries, err := os.ReadDir(cache); err != nil || len(entries) != 0 {
		t.Fatalf("residual object stores: %v, %v", entries, err)
	}
}
