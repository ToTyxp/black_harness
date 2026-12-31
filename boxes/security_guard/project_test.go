package securityguard

import (
	"encoding/json"
	"errors"
	"os"
	"testing"

	"bbx-go/contracts/ports/guard"
	"bbx-go/contracts/ports/worktree/snapshot"
)

func TestGuardProjectContract(t *testing.T) {
	b, err := os.ReadFile("../../tests/fixtures/guard_project.json")
	if err != nil {
		t.Fatal(err)
	}
	var f struct {
		Cases []struct {
			Cmd, Agent, Action, Reason, Rule string
			Child                            bool
			Args                             map[string]any
		}
	}
	if err = json.Unmarshal(b, &f); err != nil || len(f.Cases) == 0 {
		t.Fatal(err)
	}
	repo := t.TempDir()
	for _, tc := range f.Cases {
		tc.Args["repo"] = repo
		binding := delegationLookup{current: snapshot.NewBranchInstanceSnapshot("refs/heads/feat/topic", "id")}
		binding.current.Coordinator = tc.Agent
		if tc.Child {
			binding.child = guard.NewBranchWorktreeStatus("/child", true)
			binding.child.DelegationID = "d"
			binding.child.DelegationParentRef = string(binding.current.TargetRef)
		}
		if !requiresProject(tc.Cmd) {
			t.Fatalf("missing project check for %s", tc.Cmd)
		}
		reason, err := projectDenial(tc.Cmd, tc.Args, repo, "/home", repo, binding)
		if err != nil {
			if tc.Rule != invalidRequest || tc.Reason != invalidCodex().Reason {
				t.Fatal(tc, err)
			}
		} else if reason != tc.Reason || (reason == "") != (tc.Action == "abstain") {
			t.Error(tc, reason)
		}
	}
}

func TestGuardProjectHandoff(t *testing.T) {
	repo := t.TempDir()
	args := map[string]any{"repo": repo, "branch": "feat/topic"}
	binding := delegationLookup{current: snapshot.NewBranchInstanceSnapshot("refs/heads/feat/topic", "id")}
	binding.current.Coordinator = "codex"
	binding.current.Contract.Protect = []string{"docs/**"}
	args["slices"] = []any{map[string]any{"scope": map[string]any{"allowed": []string{"docs/**"}}, "edits": []any{map[string]any{"op": "delete", "path": "docs/locked"}}}}
	if reason, err := projectDenial("submit", args, repo, "/home", repo, binding); err != nil || reason != "Inline edit targets a protected path." {
		t.Fatal(reason, err)
	}
	if reason, err := projectDenial("submit", args, repo, "/home", t.TempDir(), binding); err != nil || reason == "" {
		t.Fatal(reason, err)
	}
	for _, bad := range []map[string]any{nil, {"repo": "bad\x00"}, {"repo": repo + "/missing"}, {"repo": repo}} {
		if _, err := projectDenial("submit", bad, repo, "/home", repo, nil); err == nil {
			t.Fatal(bad)
		}
	}
	binding.child = guard.NewBranchWorktreeStatus("/child", true)
	if reason, err := projectDelegation(repo, "feat/topic--dep-doc", args, binding); err != nil || reason != "Cannot verify the delegation parent." {
		t.Fatal(reason, err)
	}
	if _, err := projectDelegation(repo, "feat/topic", args, binding); err == nil {
		t.Fatal("missing parent accepted")
	}
	args["action"] = "open"
	if _, err := projectDelegation(repo, "feat/topic", args, gateLookup{err: errors.New("unavailable")}); err == nil {
		t.Fatal("lost lookup error")
	}
	binding.current.Contract.DelegationDepth = 1
	if reason, err := projectDelegation(repo, "feat/topic", args, binding); err != nil || reason != codexInstance {
		t.Fatal(reason, err)
	}
}
