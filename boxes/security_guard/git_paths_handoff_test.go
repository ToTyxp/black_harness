package securityguard

import (
	"os"
	"path/filepath"
	"slices"
	"testing"
)

func TestBranchGitPathsHandoff(t *testing.T) {
	dir := mergeFixture(t)
	path := filepath.Join(dir, "file")
	if err := os.WriteFile(path, []byte("base"), 0600); err != nil {
		t.Fatal(err)
	}
	invokeFixtureGit(t, dir, "add", "file")
	invokeFixtureGit(t, dir, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "base")
	if err := os.WriteFile(path, []byte("index"), 0600); err != nil {
		t.Fatal(err)
	}
	invokeFixtureGit(t, dir, "add", "file")
	if err := os.Remove(path); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "new"), nil, 0600); err != nil {
		t.Fatal(err)
	}
	for _, tc := range []struct {
		sub  string
		args []string
		want []string
	}{
		{"commit", nil, []string{"file"}},
		{"commit", []string{"-a"}, []string{"file", "file"}},
		{"commit", []string{"file"}, []string{"file", "file"}},
		{"restore", []string{"-S"}, []string{"file", "file"}},
		{"restore", []string{"-s", "HEAD"}, []string{"file", "file"}},
		{"add", nil, []string{"file", "new"}},
		{"add", []string{"-f", "new"}, []string{"new"}},
		{"reset", []string{"--soft"}, nil},
		{"reset", []string{"--hard", "HEAD"}, []string{"file", "file"}},
		{"reset", []string{"file"}, []string{"file"}},
	} {
		operands, source, err := gitOperands(tc.sub, tc.args)
		if tc.sub == "commit" {
			operands, source, err = branchGitPaths(tc.sub, tc.args, "", false)
		}
		if err != nil {
			t.Fatal(err)
		}
		got, err := changedGitPaths(tc.sub, tc.args, dir, dir, operands, source)
		if err != nil || !slices.Equal(got, tc.want) {
			t.Errorf("%s %v, got %v, %v, want %v", tc.sub, tc.args, got, err, tc.want)
		}
	}
	missing := filepath.Join(dir, "missing")
	for _, sub := range []string{"commit", "reset"} {
		if _, err := changedGitPaths(sub, []string{"tree"}, missing, missing, []string{"tree"}, "tree"); err == nil {
			t.Fatal("missing repo accepted")
		}
	}
}
