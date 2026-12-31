package integration

import (
	"encoding/json"
	"os"
	"testing"

	"bbx-go/contracts/primitives/pathrules"
)

func TestPathRulesFrozenOverlap(t *testing.T) {
	var fixture struct {
		Baseline string
		Cases    []struct{ Left, Right, Witness string }
	}
	data, err := os.ReadFile("../fixtures/pathrules_overlap.json")
	if err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(data, &fixture); err != nil {
		t.Fatal(err)
	}
	if fixture.Baseline != "34b70c13aa33e8052f001f2d97695b91aea87f88" || len(fixture.Cases) == 0 {
		t.Fatal("missing original overlap cases")
	}
	for _, tc := range fixture.Cases {
		a, err := pathrules.CompileScope([]string{tc.Left}, true)
		if err != nil {
			t.Fatal(err)
		}
		b, err := pathrules.CompileScope([]string{tc.Right}, true)
		if err != nil {
			t.Fatal(err)
		}
		if got, err := pathrules.WriteScopesOverlap(a, b); err != nil || got != tc.Witness {
			t.Errorf("overlap %q x %q: %q %v, want %q", tc.Left, tc.Right, got, err, tc.Witness)
		}
	}
}
