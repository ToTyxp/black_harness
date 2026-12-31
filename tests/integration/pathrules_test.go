package integration

import (
	"encoding/json"
	"os"
	"testing"

	"bbx-go/contracts/primitives/pathrules"
)

func TestPathRulesFrozenPaths(t *testing.T) {
	var fixture struct {
		Baseline string
		Cases    []struct {
			Path, Fold string
			Metadata   bool
		}
	}
	data, err := os.ReadFile("../fixtures/pathrules.json")
	if err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(data, &fixture); err != nil {
		t.Fatal(err)
	}
	if fixture.Baseline != "34b70c13aa33e8052f001f2d97695b91aea87f88" || len(fixture.Cases) == 0 {
		t.Fatal("missing frozen path rules")
	}
	for _, tc := range fixture.Cases {
		path, err := pathrules.RepoPath(tc.Path)
		if err != nil || path != tc.Path || pathrules.Fold(path) != tc.Fold || pathrules.IsMetadataPath(path) != tc.Metadata {
			t.Errorf("input %q: path=%q error=%v fold=%q metadata=%v, expected %q and %v", tc.Path, path, err, pathrules.Fold(path), pathrules.IsMetadataPath(path), tc.Fold, tc.Metadata)
		}
	}
}
