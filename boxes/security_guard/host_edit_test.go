package securityguard

import (
	"encoding/json"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"

	"bbx-go/contracts/ports/guard"
)

func TestGuardEditContract(t *testing.T) {
	data, err := os.ReadFile("../../tests/fixtures/guard_edit.json")
	if err != nil {
		t.Fatal(err)
	}
	var f struct {
		Lock, Child string
		Cases       []struct {
			Tool, Reason, Rule     string
			Action                 guard.VerdictAction
			Args                   map[string]any
			Unlocked, Unregistered bool
		}
	}
	if err = json.Unmarshal(data, &f); err != nil || len(f.Cases) == 0 {
		t.Fatal(err)
	}
	paths := ProtectedPaths{Home: "/example/home", Host: true, ProtectSliceWorktrees: true}
	for i, tc := range f.Cases {
		lock := Authenticate(guard.HostToolRequest{LastUserInput: f.Lock}).Lock
		status := guard.NewBranchWorktreeStatus(f.Child, !tc.Unregistered)
		status.Protect = []string{"src/frozen"}
		status.ActiveWorkerScopes = [][]string{{"src/busy"}}
		args := map[string]any{}
		for k, v := range tc.Args {
			args[strings.ToLower(k)] = v
		}
		targets, err := toolPaths(args, f.Child, paths.Home, !tc.Unlocked)
		if err != nil {
			t.Fatal(err)
		}
		st := &status
		if tc.Unlocked {
			lock, st = nil, nil
		}
		got, err := editTool(tc.Tool, args, f.Child, paths, targets, lock, st)
		if err != nil || got.Action != tc.Action || got.Rule != tc.Rule || got.Reason != tc.Reason {
			t.Errorf("%d: %+v %v want %+v", i, got, err, tc)
		}
	}
}

func TestGuardEditHandoff(t *testing.T) {
	paths := ProtectedPaths{Home: "/example", ProtectSliceWorktrees: true, Roots: flagSet("/child/protect")}
	lock := guard.SubagentLock{Role: guard.RoleDeputy}
	status := guard.NewBranchWorktreeStatus("/child", true)
	status.AllowedScope = []string{"src/**"}
	for _, tc := range []struct{ path, rule string }{
		{"/child/src/docs", ""}, {"/child/other", deputyOutside}, {"/child/protect", deputyProtected},
	} {
		got, err := editTool("write_file", nil, "/child", paths, []string{tc.path}, &lock, &status)
		if err != nil || got.Rule != tc.rule || (got.Action == guard.VerdictDeny) != (tc.rule != "") {
			t.Errorf("edit %s %+v %v", tc.path, got, err)
		}
	}
	status.AllowedScope = []string{"../bad"}
	for _, st := range []*guard.BranchWorktreeStatus{nil, &status} {
		got, err := editTool("write_file", nil, "/child", paths, []string{"/child/src/file"}, &lock, st)
		if err != nil || got.Action != guard.VerdictDeny {
			t.Fatal(got, err)
		}
	}
	root := t.TempDir()
	dest := filepath.Join(root, "dest")
	if err := os.Mkdir(dest, 0700); err != nil {
		t.Fatal(err)
	}
	name := filepath.Join(root, "source")
	if err := os.WriteFile(name, []byte("sample"), 0600); err != nil {
		t.Fatal(err)
	}
	moved := filepath.Join(dest, "source")
	args := map[string]any{"source": name, "destination": dest}
	got, err := toolWriteTargets("move_file", []string{dest, name}, args, root, paths.Home)
	if err != nil || !reflect.DeepEqual(got, []writeTarget{{Path: name}, {Path: moved}}) {
		t.Fatal(got, err)
	}
	paths.Roots = flagSet(moved)
	if v, err := editTool("move_file", args, root, paths, []string{name, dest}, nil, nil); err != nil || v.Rule != protectedPath {
		t.Fatal(v, err)
	}
	if err := os.Symlink("source", moved); err != nil {
		t.Fatal(err)
	}
	if _, err := toolWriteTargets("move_file", []string{name, dest}, args, root, paths.Home); err == nil {
		t.Fatal("cyclic destination")
	}
	for _, tc := range []struct {
		tool  string
		paths []string
	}{
		{"move_file", []string{name}}, {"delete_file", []string{moved}}, {"move_file", []string{moved, name}}, {"move_file", []string{name, moved}},
	} {
		if _, err := editTool(tc.tool, nil, root, ProtectedPaths{}, tc.paths, nil, nil); err == nil {
			t.Fatal(tc)
		}
	}
	if err := os.Remove(moved); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink("../.bbx-worktrees-demo", moved); err != nil {
		t.Fatal(err)
	}
	paths.Roots = nil
	if got, err := editTool("move_file", args, root, paths, []string{name, dest}, nil, nil); err != nil || got.Rule != "guard:host.slice_write" {
		t.Fatal(got, err)
	}
	if got, err := directoryEditDenial("delete_directory", []writeTarget{{Path: dest, Subtree: true}}, &guard.BranchWorktreeStatus{ChildWT: root}, ProtectedPaths{}, BranchWriteScope{Role: guard.RoleDeputy}); err != nil || got == nil || got.Rule != deputyOutside {
		t.Fatal(got, err)
	}
	if err := os.Remove(moved); err != nil {
		t.Fatal(err)
	}
	if err := os.Mkdir(filepath.Join(dest, ".git"), 0700); err != nil {
		t.Fatal(err)
	}
	if got, err := editTool("delete_directory", nil, root, ProtectedPaths{}, []string{dest}, nil, nil); err != nil || got.Action != guard.VerdictDeny {
		t.Fatal(got, err)
	}
}
