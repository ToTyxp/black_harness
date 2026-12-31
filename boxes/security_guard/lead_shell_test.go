package securityguard

import (
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"

	"bbx-go/contracts/ports/guard"
	"bbx-go/contracts/ports/worktree/snapshot"
	"bbx-go/vocab"
)

func TestGuardLeadContract(t *testing.T) {
	data, err := os.ReadFile("../../tests/fixtures/guard_lead.json")
	if err != nil {
		t.Fatal(err)
	}
	var f struct {
		Repo, Child, CWD string
		Cases            []struct {
			Source, Action, Reason, Rule string
			Registered                   bool
		}
	}
	if err = json.Unmarshal(data, &f); err != nil || len(f.Cases) == 0 {
		t.Fatal(err)
	}
	lock := guard.SubagentLock{Role: guard.RoleSquadLead, Repo: f.Repo, Branch: "feat/a"}
	for _, tc := range f.Cases {
		status := guard.NewBranchWorktreeStatus(f.Child, tc.Registered)
		commands := SplitCommands(tc.Source, "/home")
		s, err := resolveLeadShell(commands, f.CWD, ProtectedPaths{Home: "/home"}, lock, status, "", tc.Source)
		if err != nil {
			t.Fatal(err)
		}
		if tc.Action == "deny" {
			if s.Mode != "" || leadCWDDenial(lock, status, commands) != tc.Reason || tc.Rule != branchProtect {
				t.Errorf("%s: %+v, %s", tc.Source, s, leadCWDDenial(lock, status, commands))
			}
		} else if tc.Action != "allow" || s.Mode == "" || s.Frozen || s.CWD != s.Boundary || s.Mode == "child_wt" && !status.Registered {
			t.Errorf("%s: %+v", tc.Source, s)
		}
	}
}

type gateLookup struct {
	guard.BranchBindingLookup
	branch snapshot.BranchInstanceSnapshot
	err    error
}

func (l gateLookup) ActiveBranch(repo, branch string) (snapshot.BranchInstanceSnapshot, error) {
	return l.branch, l.err
}

func TestGuardLeadHandoff(t *testing.T) {
	lock := guard.SubagentLock{Role: guard.RoleSquadLead, Repo: "/project", Branch: "feat/a"}
	ref, err := vocab.ParseBranchRef(lock.Branch, true, "vocab")
	if err != nil {
		t.Fatal(err)
	}
	binding := gateLookup{branch: snapshot.NewBranchInstanceSnapshot(ref, "id")}
	binding.branch.Contract.Gate = " cd src && go test ./... "
	gate := sourceGate(binding, lock)
	if gate != "cd src && go test ./..." {
		t.Fatal(gate)
	}
	binding.err = errors.New("unavailable")
	if got := sourceGate(binding, lock); got != "" {
		t.Fatal(got)
	}
	// Fixture locations are names only. The real test sandbox is inside
	// .git, which cannot be used as an authorized checkout.
	child := "/example-child"
	status := guard.NewBranchWorktreeStatus(child, true)
	paths := ProtectedPaths{Home: child}
	for _, tc := range []struct {
		src, cwd string
		frozen   bool
		count    int
	}{
		{gate, child, true, 2},
		{"cd '" + child + "' && " + gate, "/example", true, 2},
		{gate + " && pwd", child, false, 2},
		{"cd .git && pwd", child, false, 2},
		{"git --no-pager -C '" + child + "' status --short", "/example", false, 1},
		{"git status", child, false, 1},
		{"git -C missing status", child, false, 1},
	} {
		commands := SplitCommands(tc.src, child)
		got, err := resolveLeadShell(commands, tc.cwd, paths, lock, status, gate, tc.src)
		if err != nil || got.Mode != "child_wt" || got.Frozen != tc.frozen || len(got.Commands) != tc.count {
			t.Fatalf("%s: %+v %v", tc.src, got, err)
		}
		if strings.HasPrefix(tc.src, "git --no-pager") && !slices.Equal(got.Commands[0].Words, []string{"git", "--no-pager", "status", "--short"}) {
			t.Fatal(got)
		}
	}
	child = t.TempDir()
	status.ChildWT = child
	loop := filepath.Join(child, "loop")
	if err := os.Symlink(loop, loop); err != nil {
		t.Fatal(err)
	}
	for _, tc := range []struct{ src, cwd string }{{"pwd", loop}, {"cd loop && pwd", child}, {"cd x\x00 && pwd", child}} {
		if _, err := resolveLeadShell(SplitCommands(tc.src, child), tc.cwd, paths, lock, status, gate, tc.src); err == nil {
			t.Errorf("accepted %q at %q", tc.src, tc.cwd)
		}
	}
}
