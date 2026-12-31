package securityguard_test

import (
	"reflect"
	"testing"

	securityguard "bbx-go/boxes/security_guard"
	"bbx-go/contracts/ports/guard"
)

func TestTurnSandboxHandoff(t *testing.T) {
	home := t.TempDir()
	t.Setenv("HOME", home)
	req := guard.TurnSandboxRequest{Role: "worker", Sandbox: "readonly", CWD: home + "/worker", Repo: home + "/repo"}
	p, err := securityguard.ResolveTurnSandbox(req)
	if err != nil || p.GitDirAccess != "none" || p.AllowGitWrite || p.Filesystem[req.Repo] != "none" {
		t.Fatal(p, err)
	}
	raw := p.ToDict()
	reloaded, err := guard.TurnSandboxPolicyFromDict(raw)
	if err != nil || !reflect.DeepEqual(p, reloaded) {
		t.Fatal(reloaded, err)
	}
	raw["allow_git_write"] = true
	if _, err := guard.TurnSandboxPolicyFromDict(raw); err == nil {
		t.Fatal("changed worker policy accepted")
	}
}
