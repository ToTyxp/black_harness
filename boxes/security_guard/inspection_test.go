package securityguard

import (
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"

	"bbx-go/contracts/policies/guardpolicy"
	"bbx-go/contracts/ports/guard"
)

func TestGuardInspectionContract(t *testing.T) {
	data, err := os.ReadFile("../../tests/fixtures/guard_inspection.json")
	if err != nil {
		t.Fatal(err)
	}
	var f struct {
		CWD   string
		Cases []struct {
			Source, Denied, Rule, Branch string
			Confirm, Ask                 []string
			Worker, Readonly, Frozen     bool
		}
	}
	if err = json.Unmarshal(data, &f); err != nil || len(f.Cases) == 0 {
		t.Fatal(err)
	}
	paths := ProtectedPaths{Home: "/example/home", Roots: flagSet("/blocked")}
	for _, tc := range f.Cases {
		opts := ShellOptions{Worker: tc.Worker, Readonly: tc.Readonly, FrozenGate: tc.Frozen, BranchLeadMode: tc.Branch, BranchScope: DefaultBranchWriteScope()}
		if tc.Worker {
			opts.Boundary = f.CWD
		}
		got, err := InspectShell(SplitCommands(tc.Source, paths.Home), f.CWD, paths, opts)
		if err != nil || got.Denied != tc.Denied || got.Rule != tc.Rule || !slices.Equal(got.Confirm, tc.Confirm) || !slices.Equal(got.Ask, tc.Ask) {
			t.Errorf("%q: %+v, %v want %+v", tc.Source, got, err, tc)
		}
	}
}

func TestGuardInspectionHandoff(t *testing.T) {
	paths := ProtectedPaths{Home: "/example/home", ProtectSliceWorktrees: true}
	const cwd = "/example"
	inspect := func(cmd string, opts ShellOptions) ShellCheck {
		t.Helper()
		check, err := InspectShell(SplitCommands(cmd, paths.Home), cwd, paths, opts)
		if err != nil {
			t.Fatalf("%q: %v", cmd, err)
		}
		return check
	}
	writable := guard.TurnSandboxPolicy{Role: "exec", Sandbox: "cow", CWD: cwd, Repo: cwd, GitDirAccess: "read", WritableRoots: []string{cwd}}
	for _, tc := range []struct {
		cmd    string
		denied bool
	}{
		{"touch file", false}, {"touch ../out", true}, {"touch -Z file", true}, {"sh -c 'cat file'", false}, {"sh -c 'git push'", true},
	} {
		check := inspect(tc.cmd, ShellOptions{RPCPolicy: &writable})
		if (check.Denied != "") != tc.denied {
			t.Errorf("%q: %+v", tc.cmd, check)
		}
	}
	if got := inspect("env -- ./bin/bbx-release", ShellOptions{}); !slices.Equal(got.Confirm, []string{"bbx-release"}) {
		t.Fatal(got)
	}
	if got := inspect("echo bbx-release", ShellOptions{}); len(got.Confirm) != 0 {
		t.Fatal(got)
	}
	depth := guardpolicy.GetGuardPolicy().Limits.NestedShellMaxDepth
	if got := inspect("sh -c 'echo x'", ShellOptions{Depth: depth}); !slices.Equal(got.Confirm, []string{"nested shell depth"}) {
		t.Fatal(got)
	}
	if got := inspect("sh -c 'echo x'", ShellOptions{Depth: depth, Worker: true}); got.Denied == "" {
		t.Fatal(got)
	}
	var script strings.Builder
	for i, n := 0, 1; n <= ShellMaxBindingStates; i, n = i+1, n*2 {
		fmt.Fprintf(&script, "test -d . && N%d=x; ", i)
	}
	if got := inspect(script.String(), ShellOptions{}); got.Denied != "Too many possible shell variable bindings." {
		t.Fatal(got)
	}
	for _, tc := range []struct{ cmd, rule string }{{"echo x > frozen", branchProtect}, {"cat frozen", ""}, {"cd ../escape", protectedPath}, {"touch frozen", branchProtect}} {
		check := inspect(tc.cmd, ShellOptions{Worker: true, Boundary: cwd, BranchLeadMode: "child_wt", BranchScope: BranchWriteScope{Role: guard.RoleSquadLead, Protect: []string{"frozen"}}})
		if check.Rule != tc.rule {
			t.Errorf("%q: %+v", tc.cmd, check)
		}
	}
	if _, err := InspectShell(SplitCommands("echo ok", paths.Home), cwd, paths, ShellOptions{RPCPolicy: &guard.TurnSandboxPolicy{Sandbox: "invalid"}}); err == nil {
		t.Fatal("invalid policy accepted")
	}
	if _, err := InspectShell(SplitCommands("./bad\x00 argument", paths.Home), cwd, paths, ShellOptions{}); err == nil {
		t.Fatal("invalid program name")
	}
}

func TestGuardVerificationContract(t *testing.T) {
	for _, tc := range []struct {
		cmd, dir string
		deny     bool
	}{
		{"", "/example", true}, {"# comment", "/example", true}, {"echo ok", "/example", false}, {"git push", "/example", true}, {"go test ./...", "/example", false}, {"echo ok", "/example\x00", true}, {"bbx-release", "/example", true},
	} {
		if got := ValidateVerifyCommand(tc.cmd, tc.dir); (got != nil) != tc.deny {
			t.Errorf("%q: expected denial=%v, got %v", tc.cmd, tc.deny, got)
		}
	}
	if _, err := verificationReason("pwd", "/example", "bad\x00"); err == nil {
		t.Fatal("invalid home")
	}
}

func TestGuardInspectionEvidenceErrors(t *testing.T) {
	root := t.TempDir()
	loop := filepath.Join(root, "loop")
	if err := os.Symlink("loop", loop); err != nil {
		t.Fatal(err)
	}
	paths := ProtectedPaths{Home: root, ProtectSliceWorktrees: true, Roots: flagSet(filepath.Join(root, "blocked"))}
	s := shellInspection{paths: paths, opts: ShellOptions{Boundary: root, BranchLeadMode: "child_wt", BranchScope: DefaultBranchWriteScope()}}
	for _, tc := range []struct{ cmd, rule string }{{"touch loop", rpcEscalation}, {"touch blocked", rpcOutside}} {
		p := checkedSegment{ParsedSegment: parseTurnSegment(t, tc.cmd, root), pathRule: rpcOutside}
		if check := s.rpcTargets(p); check.Rule != tc.rule || check.Denied == "" {
			t.Errorf("%s: %+v", tc.cmd, check)
		}
	}
	bad := checkedSegment{ParsedSegment: parseTurnSegment(t, "touch --unknown file", root), writes: true}
	if check := s.branchCheck(bad); check.Denied == "" || check.Rule != branchProtect {
		t.Fatal(check)
	}
	folder := filepath.Join(root, "example")
	if err := os.MkdirAll(filepath.Join(folder, ".git"), 0700); err != nil {
		t.Fatal(err)
	}
	p := checkedSegment{ParsedSegment: parseTurnSegment(t, "rm -r example", root), writes: true, gitCWD: root}
	if check, err := s.pathDenials(p, root, false, false); err != nil || check.Denied != branchGlobDeny || check.Rule != branchProtect {
		t.Fatal(check, err)
	}
	commands := SplitCommands("echo ok", root)
	visible, err := s.variants(commands)
	if err != nil {
		t.Fatal(err)
	}
	chain := newShellChain(commands, root, s.opts)
	chain.locations[loop] = struct{}{}
	if _, err = s.walk(commands, visible, chain, false, nil); err == nil {
		t.Fatal("directory loop")
	}
	check, err := InspectShell(SplitCommands("echo ok)", root), root, paths, ShellOptions{FrozenGate: true})
	if err != nil || check.Denied != unbalanced {
		t.Fatal(check, err)
	}
}
