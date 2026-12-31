package securityguard

import (
	"encoding/json"
	"os"
	"os/exec"
	"path/filepath"
	"testing"
)

func invokeFixtureGit(t *testing.T, repo string, args ...string) string {
	t.Helper()
	cmd := exec.Command("git", args...)
	cmd.Dir = repo
	cmd.Env = []string{"HOME=" + repo, "PATH=" + os.Getenv("PATH"), "TMPDIR=" + repo, "GIT_CONFIG_NOSYSTEM=1"}
	data, err := cmd.CombinedOutput()
	if err != nil {
		t.Fatalf("git %v: %s %v", args, data, err)
	}
	return string(data)
}

func mergeFixture(t *testing.T) string {
	t.Helper()
	dir := t.TempDir()
	invokeFixtureGit(t, dir, "init", "--template=", "-q", "-b", "feat/test")
	return dir
}

func parsedMerge(t *testing.T, source, cwd string) ParsedSegment {
	t.Helper()
	segment := SplitCommands(source, "/home")[0]
	words, _ := VisibleExecution(segment)
	parsed, err := ParseSegment(segment, words, cwd, ProtectedPaths{Home: "/home"})
	if err != nil {
		t.Fatal(err)
	}
	return parsed
}

func TestGitMergeContextContract(t *testing.T) {
	b, err := os.ReadFile("../../tests/fixtures/guard_gitmergecontext.json")
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Cases []struct {
			Command string
			Confirm bool
		}
	}
	if err = json.Unmarshal(b, &fixture); err != nil {
		t.Fatal(err)
	}
	dir := mergeFixture(t)
	for _, tc := range fixture.Cases {
		cmd := parsedMerge(t, tc.Command, dir)
		if safe := isSafeFeatureMerge(cmd, dir, false); safe == tc.Confirm {
			t.Errorf("%q safe=%t, baseline confirm=%t", tc.Command, safe, tc.Confirm)
		}
	}
}

func TestGitMergeVisibility(t *testing.T) {
	if safeLocalMergeHooks(filepath.Join(t.TempDir(), "deleted"), false) {
		t.Fatal("missing checkout accepted")
	}
	dir := mergeFixture(t)
	cmd := parsedMerge(t, "git merge --ff-only topic", dir)
	if isSafeFeatureMerge(cmd, dir, true) {
		t.Fatal("uncertain HEAD accepted")
	}
	// A fresh directory can still inherit the parent repository. Detach the
	// fixture's own HEAD so symbolic-ref must report no branch on every tree.
	invokeFixtureGit(t, dir, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-q", "--allow-empty", "-m", "base")
	invokeFixtureGit(t, dir, "switch", "-q", "--detach", "HEAD")
	if isSafeFeatureMerge(cmd, dir, false) {
		t.Fatal("detached HEAD accepted")
	}
	if hasSafeMergeArgs([]string{"--ff-only", ""}) || hasSafeMergeOptions([]string{"-C", ""}) {
		t.Fatal("empty argument accepted")
	}
	if !hasSafeMergeOptions([]string{"-C", "sub"}) {
		t.Fatal("legitimate directory rejected")
	}
	if !changesGitPrefix("--split-string=git") || changesGitPrefix("env") {
		t.Fatal("bad prefix classification")
	}
	if _, err := (gitProbe{dir: dir, objectDirectory: filepath.Join(dir, ".git", "objects")}).paths("config", "--get-all", "not.present"); err == nil {
		t.Fatal("missing setting ignored")
	}
	invokeFixtureGit(t, dir, "symbolic-ref", "HEAD", "refs/heads/main")
	if isSafeFeatureMerge(cmd, dir, false) {
		t.Fatal("main accepted")
	}
}
