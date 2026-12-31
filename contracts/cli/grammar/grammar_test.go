package grammar_test

import (
	"encoding/json"
	"errors"
	"os"
	"reflect"
	"slices"
	"strings"
	"testing"

	"bbx-go/contracts/cli/grammar"
)

type pythonOption struct {
	Flag, Dest  string
	TakesValue  bool `json:"takes_value"`
	Required    bool
	Default     any
	FileOperand bool   `json:"file_operand"`
	MutexGroup  string `json:"mutex_group"`
	Choices     []string
	MCPExposed  bool `json:"mcp_exposed"`
}

// The fixture comes from cli_contract.BBX_SUBCOMMANDS and build_bbx_parser
// (ArgumentParser, resolve_repo=False) without installing runtime handlers.
func TestGrammarContract(t *testing.T) {
	var fixture struct {
		Version  string
		Commands []struct {
			Name           string
			Repo           bool
			MCPRepoDefault string `json:"mcp_repo_default"`
			Positionals    [][2]any
			Options        []pythonOption
		}
		Cases []struct {
			Argv   []string
			Code   int
			Text   string
			Values map[string]any
		}
	}
	data, err := os.ReadFile("../../../tests/fixtures/grammar.json")
	if err != nil {
		t.Fatal(err)
	}
	if err = json.Unmarshal(data, &fixture); err != nil {
		t.Fatal(err)
	}
	commands := grammar.Commands()
	if grammar.ContractVersion != fixture.Version || len(commands) != len(fixture.Commands) || len(fixture.Cases) == 0 {
		t.Fatal("grammar snapshot mismatch")
	}
	for i, want := range fixture.Commands {
		got := commands[i]
		if got.Name != want.Name || got.Repo != want.Repo || got.MCPRepoDefault != want.MCPRepoDefault || len(got.Positionals) != len(want.Positionals) || len(got.Options) != len(want.Options) {
			t.Fatalf("command %d: got %+v want %+v", i, got, want)
		}
		for j, p := range want.Positionals {
			if got.Positionals[j].Name != p[0] || got.Positionals[j].Required != p[1] {
				t.Fatalf("%s operand %d: got %+v want %v", got.Name, j, got.Positionals[j], p)
			}
		}
		for j, opt := range want.Options {
			if opt.Dest == "" {
				opt.Dest = strings.ReplaceAll(opt.Flag[2:], "-", "_")
			}
			actual := got.Options[j]
			if actual.Flag != opt.Flag || actual.Dest != opt.Dest || actual.TakesValue != opt.TakesValue ||
				actual.Required != opt.Required || actual.Default != opt.Default || actual.FileOperand != opt.FileOperand ||
				actual.MutexGroup != opt.MutexGroup || !slices.Equal(actual.Choices, opt.Choices) || actual.MCPExposed != opt.MCPExposed {
				t.Fatalf("%s %s: got %+v want %+v", got.Name, opt.Flag, actual, opt)
			}
		}
	}
	for _, c := range fixture.Cases {
		t.Run(strings.Join(c.Argv, " "), func(t *testing.T) {
			ns, err := grammar.Parse(c.Argv)
			if c.Text != "" {
				var exit *grammar.ParseError
				if !errors.As(err, &exit) || exit.Code != c.Code || exit.Error() != c.Text {
					t.Fatalf("got %v\nwant (%d) %s", err, c.Code, c.Text)
				}
				return
			}
			if err != nil {
				t.Fatal(err)
			}
			command := c.Values["command"]
			delete(c.Values, "command")
			if ns.Command != command || !reflect.DeepEqual(ns.Values, c.Values) {
				t.Fatalf("got %+v want %v %v", ns, command, c.Values)
			}
		})
	}
}

func TestHelpAndChoices(t *testing.T) {
	for _, argv := range [][]string{{"bbx", "-h"}, {"bbx", "status", "--help"}} {
		if !grammar.IsHelp(argv) {
			t.Errorf("unrecognized help %v", argv)
		}
	}
	for _, argv := range [][]string{nil, {"bbx", "work", "-h"}, {"bbx", "status", "repo", "--help"}, {"bbx", "status"}} {
		if grammar.IsHelp(argv) {
			t.Errorf("unexpected help %v", argv)
		}
	}
	_, err := grammar.ParseWithDescription([]string{"bin/my-bbx", "--help"}, "local usage")
	if err == nil || !strings.Contains(err.Error(), "usage: my-bbx ") || !strings.Contains(err.Error(), "local usage") {
		t.Fatalf("description: %v", err)
	}
	_, err = grammar.Parse([]string{"bbx", "can't"})
	if err == nil || !strings.Contains(err.Error(), `invalid choice: "can't"`) {
		t.Fatalf("invalid choice: %v", err)
	}
	if _, err = grammar.Parse(nil); err == nil || !strings.Contains(err.Error(), "required: command") {
		t.Fatalf("missing command: %v", err)
	}
	if ns, err := grammar.Parse([]string{"bbx", "--", "gc", "/r"}); err != nil || ns.Command != "gc" {
		t.Fatalf("end of options: %+v %v", ns, err)
	}
}
