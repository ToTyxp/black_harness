package hooks_test

import (
	"encoding/json"
	"os"
	"strings"
	"testing"

	"bbx-go/boxes/worktree_occ/hooks"
)

func TestOCCHookPathContract(t *testing.T) {
	var fixture struct {
		Baseline string
		Cases    []struct {
			Path   string
			Scope  map[string]any
			Result any
		}
	}
	data, err := os.ReadFile("../../../tests/fixtures/occ_hook_path.json")
	if err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(data, &fixture); err != nil {
		t.Fatal(err)
	}
	if fixture.Baseline != "34b70c13aa33e8052f001f2d97695b91aea87f88" || len(fixture.Cases) == 0 {
		t.Fatal("missing original hook cases")
	}
	for _, tc := range fixture.Cases {
		if err := hooks.CheckPath(tc.Path, tc.Scope); err != nil || tc.Result != nil {
			t.Errorf("%q: got %v want %v", tc.Path, err, tc.Result)
		}
	}
	valid := []string{"src/**"}
	for _, tc := range []struct {
		path               string
		allowed, protected any
		message            string
	}{
		{"../x", valid, valid, "Invalid repository-relative path"},
		{"src/.JJ/state", valid, valid, "Managed metadata"},
		{"src/É.go", valid, []string{"SRC/?.go"}, "Protected path"},
		{"README", valid, []string{}, "Path outside allowed scope"},
		{"src/a", valid, []any{1}, "Invalid scope pattern"},
		{"src/a", nil, []string{}, "Scope patterns must be"},
		{"src/a", []string{"src/*/*"}, []string{}, "Unsupported write scope"},
	} {
		err := hooks.CheckPath(tc.path, map[string]any{"allowed": tc.allowed, "protected": tc.protected})
		if err == nil || !strings.HasPrefix(err.Error(), tc.message) {
			t.Errorf("expected %s, got %v", tc.message, err)
		}
	}
}
