package securityguard

import (
	"encoding/json"
	"os"
	"testing"

	"bbx-go/contracts/ports/guard"
	"bbx-go/contracts/primitives/jsonstrict"
)

func TestGuardInlineContract(t *testing.T) {
	data, err := os.ReadFile("../../tests/fixtures/guard_inline.json")
	if err != nil {
		t.Fatal(err)
	}
	var f struct {
		Cases []struct {
			Args     map[string]any
			Expected string
		}
	}
	if err := json.Unmarshal(data, &f); err != nil || len(f.Cases) == 0 {
		t.Fatal(err)
	}
	for i, tc := range f.Cases {
		got := inlineEditDenial(tc.Args, nil, false)
		if tc.Expected == "" {
			if got != nil {
				t.Errorf("%d: %+v", i, got)
			}
		} else if got == nil || got.Action != guard.VerdictDeny || got.Rule != branchProtect || got.Reason != tc.Expected {
			t.Errorf("%d got %+v want %q", i, got, tc.Expected)
		}
	}
}

func TestGuardInlineHandoff(t *testing.T) {
	payload, err := jsonstrict.Decode([]byte(`{"slices":[{"scope":{"allowed":["src/**"]},"edits":[{"op":"rename","from_path":"src/old","path":"src/new"}]}]}`))
	if err != nil {
		t.Fatal(err)
	}
	args := payload.(map[string]any)
	for _, inherited := range [][]string{{"SRC/old"}, {"src/new"}} {
		if got := inlineEditDenial(args, inherited, true); got == nil || got.Rule != deputyProtected {
			t.Fatal(got)
		}
	}
	args["protect"] = []string{"docs/**"}
	if got := inlineEditDenial(args, nil, true); got != nil {
		t.Fatal(got)
	}
	args["protect"] = []any{1}
	if got := inlineEditDenial(args, nil, true); got == nil || got.Rule != deputyOutside {
		t.Fatal(got)
	}
	delete(args, "protect")
	if got := inlineEditDenial(args, []string{"../invalid"}, false); got == nil || got.Reason != "Invalid inline edits or unverifiable slice scope." {
		t.Fatal(got)
	}
	scope := args["slices"].([]any)[0].(map[string]any)["scope"].(map[string]any)
	scope["allowed"] = []any{"../invalid"}
	if got := inlineEditDenial(args, nil, true); got == nil || got.Rule != deputyOutside {
		t.Fatal(got)
	}
}
