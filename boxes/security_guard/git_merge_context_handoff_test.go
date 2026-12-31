package securityguard

import (
	"os"
	"path/filepath"
	"testing"
)

func TestGitMergeContextHandoff(t *testing.T) {
	dir := mergeFixture(t)
	const ref = "refs/heads/feat/test"
	if !gitMergeConfigIsSafe(dir, ref, false, false, nil) {
		t.Fatal("clean repository blocked")
	}
	hookDir := filepath.Join(dir, ".git", "hooks")
	if err := os.MkdirAll(hookDir, 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(hookDir, "pre-commit"), nil, 0700); err != nil {
		t.Fatal(err)
	}
	if gitMergeConfigIsSafe(dir, ref, true, false, nil) || !gitMergeConfigIsSafe(dir, ref, false, false, nil) {
		t.Fatal("continuation hook scope")
	}
	invokeFixtureGit(t, dir, "config", "core.hooksPath", os.DevNull)
	if gitMergeConfigIsSafe(dir, ref, false, false, nil) || !gitMergeConfigIsSafe(dir, ref, false, true, nil) {
		t.Fatal("unexpected hook configuration")
	}
	if !gitMergeConfigIsSafe(dir, ref, true, false, []string{"-c", "core.hooksPath=/dev/null"}) {
		t.Fatal("unrecognized explicit option")
	}
	invokeFixtureGit(t, dir, "config", "branch.feat/test.mergeOptions", "--no-edit")
	if gitMergeConfigIsSafe(dir, ref, false, true, nil) {
		t.Fatal("branch override ignored")
	}
}
