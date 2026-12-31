package integration

import (
	"encoding/json"
	"os"
	"testing"

	"bbx-go/contracts/primitives/pathrules"
)

func TestPathRulesTargetClassification(t *testing.T) {
	var f struct {
		Baseline string
		Cases    []struct {
			Pattern string
			Literal bool
		}
	}
	data, err := os.ReadFile("../fixtures/pathrules_literal.json")
	if err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(data, &f); err != nil {
		t.Fatal(err)
	}
	if f.Baseline != "34b70c13aa33e8052f001f2d97695b91aea87f88" || len(f.Cases) == 0 {
		t.Fatal("missing literal fixture")
	}
	for _, c := range f.Cases {
		atoms, err := pathrules.CompileScope([]string{c.Pattern}, true)
		if err != nil || len(atoms) != 1 || atoms[0].IsLiteralTarget() != c.Literal {
			t.Fatalf("%q classification, want %v: %v", c.Pattern, c.Literal, err)
		}
	}
}
