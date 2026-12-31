package worktree_occ

import (
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"

	"bbx-go/contracts/primitives/runtimeenv"
	"bbx-go/vocab"
)

func requireGitError(t *testing.T, err error, code string) *vocab.BbxError {
	t.Helper()
	var failure *vocab.BbxError
	if !errors.As(err, &failure) || failure.Phase != "git" || failure.Code != code || failure.Message == "" {
		t.Fatalf("want git/%s, got %#v", code, err)
	}
	return failure
}

func gitTestLine(t *testing.T, repo string, args ...string) string {
	t.Helper()
	value, err := Line(repo, args...)
	if err != nil {
		t.Fatalf("git %v: %v", args, err)
	}
	return value
}

func gitTestRepo(t *testing.T) string {
	t.Helper()
	repo := t.TempDir()
	gitTestLine(t, repo, "init", "-q", "-b", "main")
	gitTestLine(t, repo, "config", "user.name", "Test")
	gitTestLine(t, repo, "config", "user.email", "test@example.invalid")
	return repo
}

func gitTestCommit(t *testing.T, repo, file, data string) string {
	t.Helper()
	if err := os.WriteFile(filepath.Join(repo, file), []byte(data), 0600); err != nil {
		t.Fatal(err)
	}
	gitTestLine(t, repo, "add", "--", file)
	gitTestLine(t, repo, "commit", "-qm", "test")
	return gitTestLine(t, repo, "rev-parse", "HEAD")
}

type gitZoneCase struct{ Input, Override, Offset string }

func TestOCCGitContract(t *testing.T) {
	t.Setenv("GIT_DIR", "outside")
	t.Setenv("UNRELATED", "private")
	var fixture struct {
		Baseline  string
		Timezones []gitZoneCase
		Cases     []struct {
			Repo, Run, Slice, Staged, Imported string
			Args, Cmd                          []string
			Env                                map[string]string
		}
	}
	raw, err := os.ReadFile("../../tests/fixtures/occ_git.json")
	if err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(raw, &fixture); err != nil {
		t.Fatal(err)
	}
	if fixture.Baseline != "34b70c13aa33e8052f001f2d97695b91aea87f88" || len(fixture.Cases) == 0 || len(fixture.Timezones) == 0 {
		t.Fatal("missing Python Git contract")
	}
	for _, tc := range fixture.Cases {
		if !slices.Equal(GitCommand(tc.Repo, tc.Args...), tc.Cmd) || StagedRef(tc.Run, tc.Slice) != tc.Staged || ImportedRef(tc.Run, tc.Slice) != tc.Imported {
			t.Fatalf("command or ref mismatch: %+v", tc)
		}
		env := GitEnv(map[string]string{"GIT_INDEX_FILE": "index"})
		if env["GIT_INDEX_FILE"] != "index" || env["UNRELATED"] != "" || env["GIT_DIR"] != "" {
			t.Fatal("unexpected environment inheritance")
		}
		for k, v := range tc.Env {
			if env[k] != v {
				t.Errorf("%s=%s want %s", k, env[k], v)
			}
		}
	}
	repo := gitTestRepo(t)
	t.Run("Timezones", func(t *testing.T) { checkCommitTimezones(t, repo, fixture.Timezones) })
	if _, err := Head(repo); err == nil {
		t.Fatal("expected unborn HEAD")
	}
	first := gitTestCommit(t, repo, "old", "a")
	if err := os.Rename(filepath.Join(repo, "old"), filepath.Join(repo, "new\nfile")); err != nil {
		t.Fatal(err)
	}
	gitTestLine(t, repo, "add", "-A")
	gitTestLine(t, repo, "commit", "-qm", "rename")
	second, err := Head(repo)
	if err != nil || second == first {
		t.Fatalf("HEAD: %s %v", second, err)
	}
	if paths, err := DiffPaths(repo, first, second); err != nil || !slices.Equal(paths, []string{"new\nfile", "old"}) {
		t.Fatalf("diff: %q %v", paths, err)
	}
	if ok, err := OptionalAncestor(repo, first, second); err != nil || !ok {
		t.Fatalf("ancestor: %v %v", ok, err)
	}
	if ok, err := Ancestor(repo, second, first); err != nil || ok {
		t.Fatalf("reverse: %v %v", ok, err)
	}
	if ok, err := OptionalAncestor(repo, first, strings.Repeat("0", 40)); err != nil || ok {
		t.Fatalf("missing ancestor: %v %v", ok, err)
	}
	for _, replay := range []bool{true, false} {
		result, err := MergeTree(repo, replay, first, second)
		if err != nil || result.ReturnCode != 0 || strings.TrimSpace(string(result.Stdout)) != gitTestLine(t, repo, "rev-parse", "HEAD^{tree}") {
			t.Fatalf("merge-tree: %v %v", result, err)
		}
	}
	if list, err := Worktrees(repo); err != nil || len(list) != 1 || list[0].Branch != vocab.MainRef || list[0].Locked || list[0].Path != runtimeenv.ResolveCanonicalPath(repo) {
		t.Fatalf("worktrees: %v, %v", list, err)
	}
}

func TestOCCGitReferences(t *testing.T) {
	repo := gitTestRepo(t)
	first := gitTestCommit(t, repo, "file", "one")
	second := gitTestCommit(t, repo, "file", "two")
	ref := ImportedRef("run", "slice")
	for _, oid := range []string{first, first, second} {
		if err := PublishRef(repo, ref, oid); err != nil {
			t.Fatal(err)
		}
		if got, err := RefOID(repo, ref); err != nil || got != oid {
			t.Fatalf("ref: %s, %v", got, err)
		}
	}
	if got, err := RefOID(repo, strings.TrimSuffix(ref, "/slice")); err != nil || got != "" {
		t.Fatalf("ancestor matched %s, %v", got, err)
	}
	for _, target := range []string{"refs/heads/missing", vocab.MainRef} {
		gitTestLine(t, repo, "symbolic-ref", "refs/heads/indirect", target)
		_, err := RefOID(repo, "refs/heads/indirect")
		requireGitError(t, err, "SYMBOLIC_REF_DENY")
	}
}

func TestOCCGitFailures(t *testing.T) {
	repo := filepath.Join(t.TempDir(), "missing")
	result, err := Git(repo, "rev-parse", "HEAD")
	failure := requireGitError(t, err, "GIT_FAILED")
	if failure.ExitCode != result.ReturnCode || failure.ExitCode == 0 || failure.Message != strings.TrimSpace(string(result.Stderr)) {
		t.Fatalf("exit diagnostics lost: %+v", failure)
	}
	_, err = Worktrees(repo)
	requireGitError(t, err, "GIT_FAILED")
	_, err = RefOID(repo, vocab.MainRef)
	requireGitError(t, err, "GIT_FAILED")
	_, err = CommitExists(repo, "HEAD")
	requireGitError(t, err, "GIT_FAILED")
	t.Setenv("PATH", t.TempDir())
	_, err = RunGit(repo, GitOptions{Unchecked: true}, "status")
	requireGitError(t, err, "GIT_FAILED")
}

func checkCommitTimezones(t *testing.T, repo string, cases []gitZoneCase) {
	t.Helper()
	tree := gitTestLine(t, repo, "write-tree")
	for _, tc := range cases {
		t.Setenv("TZ", tc.Input)
		want := tc.Input
		var opts GitOptions
		if tc.Override != "" {
			opts.Env = map[string]string{"TZ": tc.Override}
			want = tc.Override
		}
		if got, present := GitEnv(opts.Env)["TZ"]; !present || got != want {
			t.Errorf("TZ=%q, override %q: got %q (present=%t)", tc.Input, tc.Override, got, present)
		}
		result, err := RunGit(repo, opts, "commit-tree", tree, "-m", "test")
		if err != nil {
			t.Fatal(err)
		}
		text := gitTestLine(t, repo, "cat-file", "commit", strings.TrimSpace(string(result.Stdout)))
		offsets := map[string]string{}
		for line := range strings.SplitSeq(text, "\n") {
			actor, _, _ := strings.Cut(line, " ")
			if actor == "author" || actor == "committer" {
				fields := strings.Fields(line)
				offsets[actor] = fields[len(fields)-1]
			}
		}
		if offsets["author"] != tc.Offset || offsets["committer"] != tc.Offset {
			t.Errorf("TZ=%q, override %q: got %v want %s", tc.Input, tc.Override, offsets, tc.Offset)
		}
	}
	if err := os.Unsetenv("TZ"); err != nil {
		t.Fatal(err)
	}
	if _, ok := GitEnv(nil)["TZ"]; ok {
		t.Fatal("injected a timezone when none was set")
	}
}
