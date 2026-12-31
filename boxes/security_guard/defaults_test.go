package securityguard

import (
	"encoding/json"
	"os"
	"slices"
	"testing"
)

func TestGuardDefaultsContract(t *testing.T) {
	data, err := os.ReadFile("../../tests/fixtures/guard_defaults.json")
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Cases []struct {
			Rules  []string
			Limits []int
		}
	}
	if err = json.Unmarshal(data, &fixture); err != nil {
		t.Fatal(err)
	}
	f := fixture.Cases[0]
	limits := []int{TranscriptMaxLines, TranscriptMaxRecordBytes, ApprovalPolicyMaxBytes, SliceWorktreeScanMaxDepth, GitMutationProbeTimeoutSeconds, ShellMaxBindingStates, ShellMaxWorkingDirectories}
	if !slices.Equal(limits, f.Limits) || !slices.Equal(ReleaseRuleFiles(), f.Rules) {
		t.Fatalf("limits %v, rules %v", limits, ReleaseRuleFiles())
	}
}
