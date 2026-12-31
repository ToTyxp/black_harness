package securityguard_test

import (
	"slices"
	"testing"

	securityguard "bbx-go/boxes/security_guard"
	"bbx-go/contracts/policies/guardpolicy"
)

func TestGuardDefaultsHandoff(t *testing.T) {
	expected := guardpolicy.GetGuardPolicy().HostConfirmation.ReleaseRuleFiles
	rules := securityguard.ReleaseRuleFiles()
	if len(rules) == 0 || !slices.Equal(expected, rules) {
		t.Fatalf("release rules %v, want %v", rules, expected)
	}
	rules[0] = "changed"
	if !slices.Equal(securityguard.ReleaseRuleFiles(), expected) || rules[0] == expected[0] {
		t.Fatal("consumer mutated release policy")
	}
}
