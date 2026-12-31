package securityguard

import (
	"encoding/json"
	"os"
	"testing"

	"bbx-go/contracts/cli/mcp"
	"bbx-go/contracts/ports/guard"
)

func TestGuardSubmitContract(t *testing.T) {
	b, err := os.ReadFile("../../tests/fixtures/guard_submit.json")
	if err != nil {
		t.Fatal(err)
	}
	var f struct {
		Cases []struct {
			Args     map[string]any
			Expected guard.GuardVerdict
		}
	}
	if err := json.Unmarshal(b, &f); err != nil || len(f.Cases) == 0 {
		t.Fatal(err)
	}
	for i, tc := range f.Cases {
		if _, _, err := mcp.ArgsToCLI("submit", tc.Args, nil); err != nil {
			if tc.Expected.Action != guard.VerdictDeny || tc.Expected.Rule != invalidRequest {
				t.Errorf("case %d rejected early: %v", i, err)
			}
			continue
		}
		got, err := submitDenial(tc.Args, nil, nil)
		if err != nil {
			t.Fatal(err)
		}
		if tc.Expected.Action == guard.VerdictAllow {
			if got != nil {
				t.Errorf("%d: %+v", i, got)
			}
		} else if got == nil || got.Action != tc.Expected.Action || got.Reason != tc.Expected.Reason || got.Rule != tc.Expected.Rule {
			t.Errorf("%d: %+v want %+v", i, got, tc.Expected)
		}
	}
}

func TestGuardSubmitHandoff(t *testing.T) {
	lock := guard.SubagentLock{Role: guard.RoleDeputy, Protect: []string{"src/frozen"}}
	status := guard.BranchWorktreeStatus{AllowedScope: []string{"src/**"}, Protect: []string{"src/parent"}, ActiveDelegationScopes: [][]string{{"src/busy"}}}
	check := func(args map[string]any, lock *guard.SubagentLock, status *guard.BranchWorktreeStatus, rule string) {
		t.Helper()
		got, err := submitDenial(args, lock, status)
		if rule == "error" {
			if err == nil {
				t.Fatal("missing error")
			}
			return
		}
		if err != nil || (got == nil) != (rule == "") || got != nil && (got.Rule != rule || got.Action != guard.VerdictDeny) {
			t.Fatalf("args %v: %+v %v, want rule %s", args, got, err, rule)
		}
	}
	check(nil, nil, nil, "")
	check(nil, &lock, nil, deputyOutside)
	check(nil, &lock, &status, deputyProtected)
	check(map[string]any{"protect": false}, &lock, &status, "error")
	check(map[string]any{"slices": false}, &lock, &status, "error")
	check(map[string]any{"slices": false}, nil, &status, branchProtect)
	check(map[string]any{"slices": []any{map[string]any{"scope": map[string]any{"allowed": false}}}}, nil, &status, branchProtect)
	check(map[string]any{"slices": []any{map[string]any{"scope": map[string]any{"protected": 1}}}}, &lock, &status, "error")
	check(map[string]any{"slices": []any{map[string]any{"scope": map[string]any{"allowed": []string{"src/a"}}}}}, &lock, &status, deputyProtected)
	check(map[string]any{"slices": []any{map[string]any{"scope": map[string]any{"allowed": []string{"src/a"}, "protected": []string{"src/frozen"}}}}}, &lock, &status, "")
	for _, tc := range []struct{ path, rule string }{{"src/a", ""}, {"src/frozen", deputyProtected}, {"src/parent", deputyProtected}, {"src/busy", deputyProtected}, {"other/a", deputyOutside}, {"src/a*/**", deputyOutside}} {
		check(map[string]any{"allow": []string{tc.path}, "protect": lock.Protect}, &lock, &status, tc.rule)
	}
	args := map[string]any{"protect": lock.Protect}
	check(args, &lock, &status, deputyOutside)
	status.ActiveDelegationScopes = [][]string{{"../invalid"}}
	check(args, nil, &status, branchProtect)
	status.AllowedScope = []string{"../invalid"}
	check(args, &lock, &status, deputyOutside)
	status.Protect = []string{"../invalid"}
	check(args, &lock, &status, "error")
}
