package securityguard_test

import (
	"testing"

	securityguard "bbx-go/boxes/security_guard"
	"bbx-go/contracts/ports/guard"
)

func TestGuardRPCHandoff(t *testing.T) {
	t.Setenv("HOME", t.TempDir())
	tmp := "/test/turn"
	policy, err := securityguard.ResolveTurnSandbox(guard.TurnSandboxRequest{Role: "review", Sandbox: "cow", CWD: "/work", Repo: "/repo", TurnTmp: &tmp})
	if err != nil {
		t.Fatal(err)
	}
	req := guard.NewRPCApprovalRequest(guard.RPCFileChangeApproval)
	req.SandboxPolicy = &policy
	req.Params["changes"] = []map[string]any{{"path": "out.txt"}}
	if got := securityguard.EvaluateRPCApproval(req); !got.Accept || got.Rule != policy.PolicyID {
		t.Fatal(got)
	}
	req.Params["changes"] = []any{map[string]any{"path": "out.txt", "kind": map[string]any{"movePath": "/repo/out.txt"}}}
	if got := securityguard.EvaluateRPCApproval(req); got.Accept || got.Rule != "guard:rpc.outside_turn_sandbox" {
		t.Fatal(got)
	}
	req.Params["changes"] = []any{map[string]any{"path": ".git/config"}}
	if got := securityguard.EvaluateRPCApproval(req); got.Accept || got.Rule != "guard:rpc.outside_turn_sandbox" {
		t.Fatal(got)
	}
}
