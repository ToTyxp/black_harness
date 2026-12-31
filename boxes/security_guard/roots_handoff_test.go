package securityguard_test

import (
	"slices"
	"testing"

	securityguard "bbx-go/boxes/security_guard"
	"bbx-go/contracts/policies/guardpolicy"
)

func TestGuardRootsHandoff(t *testing.T) {
	for _, entry := range []struct {
		get  func() []string
		want []string
	}{
		{securityguard.CredentialRoots, guardpolicy.GetGuardPolicy().Paths.CredentialRoots},
		{securityguard.CodexSensitivePaths, guardpolicy.GetGuardPolicy().Paths.CodexSensitivePaths},
		{securityguard.WorkerReadonlyRoots, guardpolicy.GetGuardPolicy().Paths.WorkerReadonlyRoots},
	} {
		roots := entry.get()
		if !slices.Equal(roots, entry.want) {
			t.Errorf("roots %v, want %v", roots, entry.want)
		}
		roots[0] = "changed"
		if !slices.Equal(entry.get(), entry.want) || entry.want[0] == "changed" {
			t.Fatal("mutable roots leaked to policy")
		}
	}
}
