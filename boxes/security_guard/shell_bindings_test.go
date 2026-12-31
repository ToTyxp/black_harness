package securityguard_test

import (
	"encoding/json"
	"fmt"
	"os"
	"slices"
	"strings"
	"testing"

	guard "bbx-go/boxes/security_guard"
	port "bbx-go/contracts/ports/guard"
)

func TestGuardBindingsContract(t *testing.T) {
	data, err := os.ReadFile("../../tests/fixtures/guard_bindings.json")
	if err != nil {
		t.Fatal(err)
	}
	var f struct {
		Home  string
		Cases []struct {
			Source         string
			Tokens, Values []string
		}
	}
	if err := json.Unmarshal(data, &f); err != nil || len(f.Cases) == 0 {
		t.Fatal(err)
	}
	for _, tc := range f.Cases {
		commands := guard.SplitCommands(tc.Source, f.Home)
		segments, err := guard.BoundSegments(commands, f.Home, nil)
		if err != nil || len(segments) != len(commands) {
			t.Fatalf("%q: %v, %v", tc.Source, segments, err)
		}
		var values, tokens []string
		for _, variant := range segments[len(segments)-1] {
			values = append(values, variant.Command.Words[1])
		}
		for _, tok := range commands[len(commands)-1].Tokens {
			tokens = append(tokens, tok.Raw)
		}
		slices.Sort(values)
		if !slices.Equal(values, tc.Values) || !slices.Equal(tokens, tc.Tokens) {
			t.Errorf("%q: got %q tokens %q, want %q tokens %q", tc.Source, values, tokens, tc.Values, tc.Tokens)
		}
	}
}

func TestGuardBindingsHandoff(t *testing.T) {
	req := port.NewHostToolRequest("run_command")
	req.Args["CommandLine"] = "export DIR=\"$ROOT\"; export BROKEN; echo \"$DIR\" <<'END'\nword\nEND\n"
	env := map[string]string{"ROOT": "docs dir"}
	segments := guard.SplitCommands(req.Args["CommandLine"].(string), "/home")
	expanded, err := guard.BoundSegments(segments, "/home", env)
	if err != nil {
		t.Fatal(err)
	}
	if !expanded[0][0].AssignmentExport || expanded[1][0].AssignmentExport || len(env) != 1 || segments[0].Words[1] != "DIR=$ROOT" {
		t.Fatalf("invalid export or mutable input: %v %v %v", expanded, segments, env)
	}
	cmd := expanded[2][0].Command
	if !cmd.Literal || !cmd.HeredocQuoted || !slices.Equal(cmd.Words, []string{"echo", "docs dir"}) || !slices.Equal(cmd.Redirects, [][2]string{{"<<", "END"}}) {
		t.Fatalf("expanded output lost command structure: %+v", cmd)
	}
}

func TestGuardBindingBudget(t *testing.T) {
	var script strings.Builder
	for i, combinations := 0, 1; combinations <= guard.ShellMaxBindingStates; i, combinations = i+1, combinations*2 {
		fmt.Fprintf(&script, "test -d . && A%d=yes; ", i)
	}
	cmds := guard.SplitCommands(script.String(), "/home")
	if result, err := guard.BoundSegments(cmds, "/home", nil); err == nil || err.Error() != "Too many possible shell variable bindings." || result != nil {
		t.Fatalf("expected state limit without a partial result, got %d commands, %v", len(result), err)
	}
}
