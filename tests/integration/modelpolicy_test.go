package integration

import (
	"encoding/json"
	"os"
	"reflect"
	"slices"
	"testing"

	"bbx-go/contracts/policies/modelpolicy"
)

func TestModelPolicyTurnResolution(t *testing.T) {
	data, err := os.ReadFile("../fixtures/modelpolicy.json")
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Cases []struct {
			Role, Error            string
			Effort, Tier, Selected *string
			Preference             []string
			Soft, Max              float64
		}
	}
	if err := json.Unmarshal(data, &fixture); err != nil || len(fixture.Cases) == 0 {
		t.Fatalf("invalid model policy fixture: %v", err)
	}
	for _, tc := range fixture.Cases {
		turn, err := modelpolicy.ResolveRoleTurnPolicy(tc.Role, modelpolicy.Overrides{Effort: tc.Effort, ServiceTier: tc.Tier})
		deadline, timeErr := modelpolicy.ResolveTurnTimeouts(tc.Role, tc.Effort)
		if tc.Error != "" {
			if err == nil || err.Error() != tc.Error || timeErr == nil || timeErr.Error() != tc.Error {
				t.Fatalf("%s: resolution %v, deadline %v, want %s", tc.Role, err, timeErr, tc.Error)
			}
			continue
		}
		if err != nil || timeErr != nil || turn.Model != nil || !reflect.DeepEqual(turn.Effort, tc.Selected) ||
			!slices.Equal(turn.ServiceTierPreference, tc.Preference) || deadline.SoftSec != tc.Soft || deadline.MaxSec != tc.Max {
			t.Fatalf("%s got %+v, %+v, %v, %v; want %+v", tc.Role, turn, deadline, err, timeErr, tc)
		}
	}
}
