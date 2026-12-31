package securityguard

import (
	"encoding/json"
	"os"
	"path/filepath"
	"testing"

	"bbx-go/contracts/ports/guard"
)

func TestGuardRPCContract(t *testing.T) {
	b, err := os.ReadFile("../../tests/fixtures/guard_rpc.json")
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Cases []struct {
			Request  guard.RPCApprovalRequest
			Decision guard.RPCApprovalDecision
		}
	}
	if err = json.Unmarshal(b, &fixture); err != nil {
		t.Fatal(err)
	}
	for i, tc := range fixture.Cases {
		if got := EvaluateRPCApproval(tc.Request); got != tc.Decision {
			t.Errorf("case %d: %+v => %+v, want %+v", i, tc.Request, got, tc.Decision)
		}
	}
}

func TestRPCInputs(t *testing.T) {
	t.Setenv("HOME", t.TempDir())
	req := guard.NewRPCApprovalRequest(guard.RPCCommandApproval)
	req.CWD = "/checkout"
	req.Repo = "/repo"
	for _, params := range []map[string]any{
		{"permissions": "bad"}, {"changes": false}, {"fileChanges": map[string]any{"a": nil}},
		{"changes": []map[string]any{{"path": "p", "oldPath": ""}}}, {"changes": []any{map[string]any{"path": "p", "kind": 1}}},
		{"permissions": map[string]any{"fileSystem": false}},
		{"permissions": map[string]any{"fileSystem": map[string]any{"read": []string{" "}}}},
		{"permissions": map[string]any{"fileSystem": map[string]any{"entries": []any{"unknown"}}}},
		{"commandActions": 1}, {"commandActions": []any{1}}, {"commandActions": []any{map[string]any{"path": ""}}},
		{"grantRoot": false}, {"cwd": false}, {"cwd": "x\x00"}, {"command": []string{}}, {"command": []string{" "}}, {"command": "\x00"},
	} {
		req.Params = params
		if got := EvaluateRPCApproval(req); got != rpcInvalid() {
			t.Errorf("%+v => %+v", params, got)
		}
	}
	for _, test := range []struct {
		in   []string
		want string
	}{
		{[]string{"sh", "-c", "echo hi"}, "echo hi"},
		{[]string{"/usr/bin/bash", "-c", "echo a"}, "echo a"},
		{[]string{"echo", "a b", ""}, "echo 'a b' ''"},
		{[]string{"echo", "a'b"}, "echo 'a'\"'\"'b'"},
	} {
		if got, ok := rpcCommand(test.in); !ok || got != test.want {
			t.Errorf("%v => %q %t", test.in, got, ok)
		}
	}
	p := guard.TurnSandboxPolicy{Role: "worker"}
	req.SandboxPolicy = &p
	if got := EvaluateRPCApproval(req); got.Rule != "guard:rpc.worker_tools_denied" {
		t.Fatal(got)
	}
	p.Role = "exec"
	p.AllowGitWrite = true
	if got := EvaluateRPCApproval(req); got != rpcInvalid() {
		t.Fatal(got)
	}
	p.AllowGitWrite = false
	if got := EvaluateRPCApproval(req); got != rpcInvalid() {
		t.Fatal(got)
	}
	if got := rpcDeniedPath(ProtectedPaths{}, "/repo", rpcAccess{path: "a\x00"}, true); got == nil || *got != rpcInvalid() {
		t.Fatal(got)
	}
}

func TestRPCUnverifiablePath(t *testing.T) {
	root := t.TempDir()
	if err := os.Symlink("link", filepath.Join(root, "link")); err != nil {
		t.Fatal(err)
	}
	policy, err := guard.NewTurnSandboxPolicy(guard.TurnSandboxPolicy{Role: "exec", Sandbox: "cow", CWD: root, Repo: "/repo", WritableRoots: []string{root}, GitDirAccess: "write"})
	if err != nil {
		t.Fatal(err)
	}
	req := guard.NewRPCApprovalRequest(guard.RPCPermissionsApproval)
	req.SandboxPolicy = &policy
	for _, params := range []map[string]any{
		{"permissions": map[string]any{}, "cwd": "link"},
		{"permissions": map[string]any{}, "grantRoot": "link"},
	} {
		req.Params = params
		if got := EvaluateRPCApproval(req); got != rpcInvalid() {
			t.Fatalf("%v: %+v", params, got)
		}
	}
	if rpcPresent(0) || rpcPresent([]string{}) || !rpcPresent("x") {
		t.Fatal("permission amendment truth value")
	}
}

func TestRPCInspectionResult(t *testing.T) {
	if decision := rpcShellDecision(ShellCheck{}, os.ErrInvalid); decision == nil || *decision != rpcInvalid() {
		t.Fatal(decision)
	}
	if decision := rpcShellDecision(ShellCheck{Denied: "command denied"}, nil); decision == nil || decision.Accept || decision.Reason != "command denied" || decision.Rule != "guard:rpc.escalation_denied" {
		t.Fatal(decision)
	}
}
