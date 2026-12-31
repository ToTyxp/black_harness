package integration

import (
	"encoding/json"
	"os"
	"testing"

	"bbx-go/contracts/policies/reviewpolicy"
)

func TestReviewPolicyGateCommands(t *testing.T) {
	data, err := os.ReadFile("../fixtures/reviewpolicy.json")
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Cases []struct {
			Command string
			Full    bool
		}
	}
	if err := json.Unmarshal(data, &fixture); err != nil || len(fixture.Cases) == 0 {
		t.Fatalf("invalid review policy fixture: %v", err)
	}
	policy := reviewpolicy.GetReviewPolicy()
	if err := reviewpolicy.ValidateGateExecutionPolicy(policy.Preflight.GateExecution); err != nil {
		t.Fatal(err)
	}
	for _, tc := range fixture.Cases {
		if got := reviewpolicy.IsFullSuiteGate(tc.Command, &policy); got != tc.Full {
			t.Errorf("%q full suite = %v, want %v", tc.Command, got, tc.Full)
		}
	}
}
