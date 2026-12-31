package integration

import (
	"encoding/json"
	"os"
	"slices"
	"testing"

	"bbx-go/contracts/primitives/schema"
)

func TestSchemaPolicyDocument(t *testing.T) {
	data, err := os.ReadFile("../fixtures/schema.json")
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Cases []struct {
			Input []any
			Items []string
			Error string
		}
	}
	if err := json.Unmarshal(data, &fixture); err != nil || len(fixture.Cases) == 0 {
		t.Fatalf("fixture: %v", err)
	}
	for _, tc := range fixture.Cases {
		policy, err := schema.CheckKeys(map[string]any{"items": tc.Input}, []string{"items"}, "policy")
		if err != nil {
			t.Fatal(err)
		}
		got, err := schema.StrTuple(policy["items"], "items")
		if tc.Error != "" {
			if err == nil || err.Error() != tc.Error {
				t.Errorf("items %v: got %v want %s", tc.Input, err, tc.Error)
			}
		} else if err != nil || !slices.Equal(got, tc.Items) {
			t.Errorf("items %v: got %v %v want %v", tc.Input, got, err, tc.Items)
		}
	}
}
