package securityguard_test

import (
	"encoding/json"
	"os"
	"reflect"
	"slices"
	"testing"

	guard "bbx-go/boxes/security_guard"
)

func TestGuardShellContract(t *testing.T) {
	data, err := os.ReadFile("../../tests/fixtures/guard_shell.json")
	if err != nil {
		t.Fatal(err)
	}
	var f struct {
		Home  string
		Cases []struct {
			Source   string
			Commands []struct {
				guard.ShellCommand
				Visible [2][]string
			}
		}
	}
	if err := json.Unmarshal(data, &f); err != nil || len(f.Cases) == 0 {
		t.Fatal(err)
	}
	for _, tc := range f.Cases {
		got := guard.SplitCommands(tc.Source, f.Home)
		if len(got) != len(tc.Commands) {
			t.Errorf("%q: got %d segments, want %d", tc.Source, len(got), len(tc.Commands))
			continue
		}
		for i, want := range tc.Commands {
			if !reflect.DeepEqual(got[i], want.ShellCommand) {
				t.Errorf("%q segment %d: got %#v, want %#v", tc.Source, i, got[i], want.ShellCommand)
			}
			words, dirs := guard.VisibleExecution(got[i])
			if !slices.Equal(words, want.Visible[0]) || !slices.Equal(dirs, want.Visible[1]) {
				t.Errorf("%q segment %d: got %q %q, want %q", tc.Source, i, words, dirs, want.Visible)
			}
		}
	}
}

func TestShellEvalFlags(t *testing.T) {
	for _, name := range []string{"sh", "bash", "zsh"} {
		if !guard.IsShell(name) {
			t.Errorf("missing %s", name)
		}
	}
	if guard.IsShell("echo") || !guard.IsShellEval("-c") || !guard.IsShellEval("-euxc") || guard.IsShellEval("-x") || guard.IsShellEval("-cx") {
		t.Fatal("shell classification")
	}
}

func TestGuardShellValueIsolation(t *testing.T) {
	input := []guard.ShellWord{{Raw: "echo"}}
	cmd := guard.DecodeCommand(input, "/home", "", [2]int{0, 4}, true)
	input[0].Raw = "changed"
	words, _ := guard.VisibleExecution(cmd)
	words[0] = "changed"
	if cmd.Tokens[0].Raw != "echo" || cmd.Words[0] != "echo" {
		t.Fatalf("visible arguments rewrote the original tokens: %+v", cmd)
	}
}
