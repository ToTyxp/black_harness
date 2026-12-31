package securityguard_test

import (
	"testing"

	securityguard "bbx-go/boxes/security_guard"
	"bbx-go/contracts/ports/guard"
)

func TestProtectedPathsHandoff(t *testing.T) {
	policy, err := guard.NewTurnSandboxPolicy(guard.TurnSandboxPolicy{Role: "review", Sandbox: "cow", CWD: "/r", WritableRoots: []string{"/r"}, GitDirAccess: "read"})
	if err != nil {
		t.Fatal(err)
	}
	p := securityguard.ProtectedPaths{ReadonlyRoots: map[string]struct{}{"/docs": {}}, Turn: &policy}
	for _, sample := range []struct {
		path          string
		write, denied bool
	}{
		{"/r/x", true, false}, {"/r/.git/config", true, true}, {"/r/.jj/file", true, true}, {"/docs/a", false, false}, {"/docs/a", true, true}, {"/other", false, true},
	} {
		got, err := p.Touches(sample.path, securityguard.TouchOptions{Write: &sample.write})
		if err != nil || got != sample.denied {
			t.Errorf("%+v: denied %v, %v", sample, got, err)
		}
	}
}
