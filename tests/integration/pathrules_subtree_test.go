package integration

import (
	"encoding/json"
	"os"
	"testing"

	"bbx-go/contracts/primitives/pathrules"
)

func TestPathRulesLiteralSubtree(t *testing.T) {
	var f struct {
		Baseline string
		Cases    []struct {
			Root, Path string
			Result     bool
		}
	}
	data, err := os.ReadFile("../fixtures/pathrules_subtree.json")
	if err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(data, &f); err != nil {
		t.Fatal(err)
	}
	if f.Baseline != "34b70c13aa33e8052f001f2d97695b91aea87f88" || len(f.Cases) == 0 {
		t.Fatal("missing scope atom fixture")
	}
	for _, c := range f.Cases {
		s, err := pathrules.Subtree(c.Root)
		if err != nil {
			t.Fatal(err)
		}
		if ok, err := pathrules.AllowsPath(c.Path, s); err != nil || ok != c.Result {
			t.Fatalf("%q under %q: %v %v", c.Path, c.Root, ok, err)
		}
	}
}
