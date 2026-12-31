package securityguard_test

import (
	"errors"
	"testing"

	securityguard "bbx-go/boxes/security_guard"
	"bbx-go/contracts/ports/guard"
	"bbx-go/vocab"
)

func TestGuardFacadeHandoff(t *testing.T) {
	home := t.TempDir()
	t.Setenv("HOME", home)
	port := securityguard.New()
	if reason, err := port.ValidateVerifyCommand("", "/repo"); err != nil || reason == nil || *reason != "Verification command is missing or malformed." {
		t.Fatal(reason, err)
	}
	if reason, err := port.ValidateBBXPaths("status", map[string]any{}, "/repo", nil, false); err != nil || reason != nil {
		t.Fatal(reason, err)
	}
	if parsed, err := port.ClassifyBBXCommand("bbx status", "/repo"); err != nil || parsed == nil || parsed.Subcommand != "status" {
		t.Fatal(parsed, err)
	}
	roots, err := port.WorkerSeatbeltDeniedPaths(nil, &home)
	if err != nil {
		t.Fatal(err)
	}
	if _, ok := roots[home+"/.ssh"]; !ok {
		t.Fatal("missing sensitive root")
	}
	p, err := port.ResolveTurnSandbox(guard.TurnSandboxRequest{Role: "exec", Sandbox: "readonly", CWD: "/checkout", Repo: "/repo"})
	if err != nil {
		t.Fatal(err)
	}
	req := guard.NewRPCApprovalRequest(guard.RPCFileChangeApproval)
	req.Params["changes"] = []any{map[string]any{"path": "target"}}
	req.SandboxPolicy = &p
	if decision, err := port.EvaluateRPCApproval(req); err != nil || decision.Accept || decision.Rule != "guard:rpc.outside_turn_sandbox" {
		t.Fatal(decision, err)
	}
	var domain *vocab.BbxError
	if err := port.CheckGitFence(home); !errors.As(err, &domain) || domain.Code != "GIT_DIRECTORY_DENY" {
		t.Fatal(err)
	}
}
