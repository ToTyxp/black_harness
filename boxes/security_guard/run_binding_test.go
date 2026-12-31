package securityguard

import (
	"encoding/json"
	"errors"
	"os"
	"reflect"
	"testing"

	"bbx-go/contracts/cli/mcp"
	"bbx-go/contracts/ports/guard"
)

type runLookup struct {
	guard.BranchBindingLookup
	required []string
	patch    *guard.SlicePatch
	matches  bool
	err      error
}

func (r *runLookup) RunMatchesBranch(repo, run, branch string, required []string, patch *guard.SlicePatch) (bool, error) {
	if repo != "/project" || run != "run-a" || branch != "feat/topic" {
		return false, errors.New("wrong binding")
	}
	r.required, r.patch = required, patch
	return r.matches, r.err
}

func TestGuardRunContract(t *testing.T) {
	data, err := os.ReadFile("../../tests/fixtures/guard_run.json")
	if err != nil {
		t.Fatal(err)
	}
	var sample struct {
		Lock     string
		Snapshot []string
		Cases    []struct {
			Tool, Expected string
			Args           map[string]any
			Matches        bool
			Required       []string
		}
	}
	if err := json.Unmarshal(data, &sample); err != nil || len(sample.Cases) == 0 {
		t.Fatal(err)
	}
	lock := Authenticate(guard.HostToolRequest{LastUserInput: sample.Lock}).Lock
	if lock == nil {
		t.Fatal("missing fixture lock")
	}
	for _, tc := range sample.Cases {
		lookup := &runLookup{matches: tc.Matches}
		command, found := mcp.Subcommand(tc.Tool)
		if !found {
			t.Fatal(tc.Tool)
		}
		got := runBindingDenial(command, tc.Args, *lock, guard.BranchWorktreeStatus{Protect: sample.Snapshot}, lookup)
		if got != tc.Expected || !reflect.DeepEqual(lookup.required, tc.Required) {
			t.Errorf("%s: %q %v, want %q %v", command, got, lookup.required, tc.Expected, tc.Required)
		}
		if command == "update-spec" && (lookup.patch == nil || lookup.patch.SliceID != "job" || !reflect.DeepEqual(lookup.patch.Patch, tc.Args["patch"])) {
			t.Fatalf("wrong patch %+v", lookup.patch)
		}
	}
}

func TestGuardRunHandoff(t *testing.T) {
	for _, tc := range []struct {
		cmd  string
		want map[string]any
	}{
		{"bbx update-spec . run-a job --patch '{\"intent\":\"new\"}'", map[string]any{"repo": ".", "run_id": "run-a", "slice_id": "job", "patch": map[string]any{"intent": "new"}}},
		{"bbx status", map[string]any{}},
		{"bbx merge-branch . feat/job aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", map[string]any{"repo": ".", "branch": "feat/job"}},
	} {
		parsed, err := ParseInvocation(SplitCommands(tc.cmd, "/home"), "/example", "/home")
		if err != nil || parsed == nil || parsed.Parsed == nil {
			t.Fatalf("%s: %+v %v", tc.cmd, parsed, err)
		}
		args, err := inlineCLIArgs(*parsed.Parsed, parsed.RepoOperand)
		if err != nil || !reflect.DeepEqual(args, tc.want) {
			t.Fatalf("got %v, want %v, error %v", args, tc.want, err)
		}
	}
	for _, bad := range []guard.ExtractedBbxCommand{{Subcommand: "merge-main"}, {Options: map[string]string{"--slices": "{"}}} {
		if _, err := inlineCLIArgs(bad, ""); err == nil {
			t.Fatal(bad)
		}
	}
	lock := guard.SubagentLock{Branch: "feat/topic", Repo: "/project"}
	for _, tc := range []struct {
		slice      string
		protection []string
		command    string
	}{
		{"..", nil, "run"}, {"job", []string{"../bad"}, "run"}, {"job", nil, "update-spec"}, {"job", nil, "reverify"},
	} {
		args := map[string]any{"run_id": "run-a", "slice_id": tc.slice}
		got := runBindingDenial(tc.command, args, lock, guard.BranchWorktreeStatus{Protect: tc.protection}, &runLookup{err: errors.New("unavailable")})
		if got != "BBX run binding cannot be verified." {
			t.Fatal(got)
		}
	}
}
