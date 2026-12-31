package grammar_test

import (
	"bbx-go/vocab"
	"encoding/json"
	"errors"
	"os"
	"reflect"
	"slices"
	"testing"

	"bbx-go/contracts/cli/grammar"
)

func TestOptionsContract(t *testing.T) {
	var fixture struct {
		Cases []struct {
			Args, Operands []string
			Flags          map[string]string
			Decoded        map[string]any
		}
		Checks []struct {
			Mode, Command, Failure string
			Flags                  map[string]any
			Operands               []string
		}
	}
	raw, err := os.ReadFile("../../../tests/fixtures/options.json")
	if err != nil {
		t.Fatal(err)
	}
	if err = json.Unmarshal(raw, &fixture); err != nil {
		t.Fatal(err)
	}
	if len(fixture.Cases) == 0 || len(fixture.Checks) == 0 {
		t.Fatal("missing option fixtures")
	}
	for _, c := range fixture.Cases {
		flags, operands := grammar.ParseSubcommandArgs(c.Args[0], c.Args[1:])
		if !reflect.DeepEqual(flags, c.Flags) || !reflect.DeepEqual(operands, c.Operands) {
			t.Errorf("%v: got %#v %#v want %#v %#v", c.Args, flags, operands, c.Flags, c.Operands)
		}
		if c.Decoded == nil {
			continue
		}
		parsed, err := grammar.Parse(append([]string{"bbx"}, c.Args...))
		if err != nil {
			t.Fatal(err)
		}
		decoded, err := grammar.DecodeNamespace(parsed)
		if err != nil {
			t.Fatalf("%v: %v", c.Args, err)
		}
		if decoded.Command != c.Decoded["command"] {
			t.Fatalf("wrong command: %s", decoded.Command)
		}
		delete(c.Decoded, "command")
		got, err := json.Marshal(decoded.Values)
		if err != nil {
			t.Fatal(err)
		}
		want, err := json.Marshal(c.Decoded)
		if err != nil {
			t.Fatal(err)
		}
		if string(got) != string(want) {
			t.Errorf("%v: got %s want %s", c.Args, got, want)
		}
	}
	for _, c := range fixture.Checks {
		check := grammar.ValidateOptions
		if c.Mode == "decoded" {
			check = grammar.ValidateDecodedOptions
		}
		failure := ""
		if err := check(c.Command, c.Flags, c.Operands); err != nil {
			failure = err.Error()
		}
		if failure != c.Failure {
			t.Errorf("%s %v %v: got %q want %q", c.Command, c.Flags, c.Operands, failure, c.Failure)
		}
	}
}

func TestDecodePreservesRawInputs(t *testing.T) {
	if _, err := grammar.DecodeNamespace(grammar.Namespace{Command: "missing"}); err == nil || err.Error() != "Unknown BBX subcommand: missing" {
		t.Fatal(err)
	}
	for _, c := range []struct {
		args    []string
		failure string
	}{
		{[]string{"status", "", "run"}, "status run_id requires repo"},
		{[]string{"submit", "/repo", "--branch=x", "--request-id=r", "--slices={"}, "--slices requires valid JSON (INVALID_JSON)"},
	} {
		parsed, err := grammar.Parse(append([]string{"bbx"}, c.args...))
		if err != nil {
			t.Fatal(err)
		}
		if _, err = grammar.DecodeNamespace(parsed); err == nil || err.Error() != c.failure {
			t.Errorf("%v got %v, want %s", c.args, err, c.failure)
		}
	}
	for _, c := range []struct {
		args []string
		key  string
		want any
	}{
		{[]string{"submit", "/repo", "--branch=x", "--request-id=r", "--protect= a , b "}, "protect", []string{"a", "b"}},
		{[]string{"run", "/repo", "r", "s", `--findings=[{ "code": "FAILED" }]`}, "findings", `[{ "code": "FAILED" }]`},
		{[]string{"update-spec", "/repo", "r", "s", "--patch=-"}, "patch", "-"},
	} {
		parsed, err := grammar.Parse(append([]string{"bbx"}, c.args...))
		if err != nil {
			t.Fatal(err)
		}
		original := parsed.Values[c.key]
		decoded, err := grammar.DecodeNamespace(parsed)
		if err != nil || !reflect.DeepEqual(decoded.Values[c.key], c.want) || !reflect.DeepEqual(original, parsed.Values[c.key]) {
			t.Errorf("%v: raw %v decoded %v (%v)", c.args, parsed, decoded, err)
		}
	}
}

func TestListForms(t *testing.T) {
	items := []string{"a", "b"}
	result, err := grammar.ParseStringListOption("--allow", items)
	if err != nil || !slices.Equal(items, result) {
		t.Fatal(result, err)
	}
	result[0] = "modified"
	if items[0] != "a" {
		t.Fatal("caller-owned list mutated")
	}
	if err := grammar.ValidateJSONOption("--protect", []any{""}); err != nil {
		t.Fatal(err)
	}
	if err := grammar.ValidateStringList("--protect", []any{""}); err == nil {
		t.Fatal("expected nonempty list items")
	}
	if err := grammar.ValidateJSONOption("--allow", []any{false}); err == nil || err.Error() != "--allow requires a JSON array of strings" {
		t.Fatal(err)
	}
	if flags, _ := grammar.ParseSubcommandArgs("wait", []string{"--lease-ids=\xff"}); flags != nil {
		t.Errorf("invalid UTF-8 accepted: %v", flags)
	}
}

func TestDelegateRawUnknownOption(t *testing.T) {
	err := grammar.ValidateOptions("delegate", map[string]any{"--branch": "feat/plan--dep-x", "--action": "abort", "--unexpected": "x"}, nil)
	if err == nil || err.Error() != "delegate abort does not accept --unexpected" {
		t.Fatal(err)
	}
}

func TestStrictJSONCause(t *testing.T) {
	for _, tc := range []struct{ flag, code, text string }{
		{`--slices=[{"key":0,"key":1}]`, "DUPLICATE_KEY", "--slices requires valid JSON (DUPLICATE_KEY)"},
		{"--allow=[bad", "INVALID_JSON", "--allow requires a valid JSON array: INVALID_JSON"},
	} {
		parsed, err := grammar.Parse([]string{"bbx", "submit", "/repo", "--branch=b", "--request-id=r", tc.flag})
		if err != nil {
			t.Fatal(err)
		}
		_, err = grammar.DecodeNamespace(parsed)
		var cause *vocab.BbxError
		if !errors.As(err, &cause) || cause.Code != tc.code || cause.Phase != "cli" || err.Error() != tc.text {
			t.Fatalf("%s: %v, cause %v", tc.flag, err, cause)
		}
	}
}
