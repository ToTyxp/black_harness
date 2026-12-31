package securityguard

import (
	"encoding/json"
	"os"
	"slices"
	"testing"

	"bbx-go/vocab"
)

func TestBranchGitPathsContract(t *testing.T) {
	data, err := os.ReadFile("../../tests/fixtures/guard_gitpaths.json")
	if err != nil {
		t.Fatal(err)
	}
	var f struct {
		Cases []struct{ Command, Reason string }
	}
	if err = json.Unmarshal(data, &f); err != nil {
		t.Fatal(err)
	}
	scope := BranchWriteScope{Protect: []string{"keep/**"}}
	for _, tc := range f.Cases {
		parsed := parsedMerge(t, tc.Command, "/repo")
		paths, _, err := branchGitPaths(parsed.GitSubcommand, parsed.GitArgs, vocab.MainRef, parsed.LiteralPathspecs())
		reason := ""
		if err != nil {
			reason = err.Error()
		}
		for _, operand := range paths {
			reason, err = branchWriteDenial("/repo/"+operand, "/repo", ProtectedPaths{Home: "/home"}, scope, false)
			if err != nil {
				t.Fatal(err)
			}
			if reason != "" {
				break
			}
		}
		if reason != tc.Reason {
			t.Errorf("%s => %q, want %q", tc.Command, reason, tc.Reason)
		}
	}
}

func TestGitPathSpecBoundaries(t *testing.T) {
	for _, args := range [][]string{{"main"}, {"--no-edit", "main"}, {"main", "--no-edit"}, {"--abort"}, {"--continue"}} {
		if _, _, err := branchGitPaths("merge", args, vocab.MainRef, false); err != nil {
			t.Fatal(err)
		}
	}
	if _, _, err := branchGitPaths("merge", []string{"other"}, vocab.MainRef, false); err == nil {
		t.Fatal("wrong base")
	}
	operands, source, err := branchGitPaths("restore", []string{"-s", "HEAD", "--", "-file"}, vocab.MainRef, false)
	if err != nil || source != "HEAD" || !slices.Equal(operands, []string{"-file"}) {
		t.Fatal(operands, source, err)
	}
	if !commitIncludesWorktree([]string{"--include"}) || commitIncludesWorktree([]string{"-m", "--all"}) {
		t.Fatal("commit selection")
	}
	for _, args := range [][]string{{"bad*"}, {"foo", ":path"}, {""}} {
		if _, _, err := branchGitPaths("add", args, vocab.MainRef, false); err == nil {
			t.Fatal("invalid operand", args)
		}
	}
}
