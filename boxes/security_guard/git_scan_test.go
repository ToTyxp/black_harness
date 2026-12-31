package securityguard

import (
	"encoding/json"
	"os"
	"reflect"
	"testing"
)

func TestGitScanContract(t *testing.T) {
	data, err := os.ReadFile("../../tests/fixtures/guard_gitscan.json")
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Cases []struct {
			Args                  []string
			Invocation, Overrides json.RawMessage
		}
	}
	if err = json.Unmarshal(data, &fixture); err != nil {
		t.Fatal(err)
	}
	check := func(got any, want json.RawMessage) {
		t.Helper()
		b, err := json.Marshal(got)
		if err != nil {
			t.Fatal(err)
		}
		var actual, expected any
		if err = json.Unmarshal(b, &actual); err != nil {
			t.Fatal(err)
		}
		if err = json.Unmarshal(want, &expected); err != nil || !reflect.DeepEqual(actual, expected) {
			t.Fatalf("wire %s, want %s (%v)", b, want, err)
		}
	}
	for _, tc := range fixture.Cases {
		sub, tail, options := GitInvocation(tc.Args)
		check([]any{sub, tail, options}, tc.Invocation)
		overrides := [][]any{}
		for _, opt := range GitOverrides(tc.Args) {
			overrides = append(overrides, []any{opt.Index, opt.Name, opt.Value})
		}
		check(overrides, tc.Overrides)
	}
}
func TestGitDirectoryAndValues(t *testing.T) {
	options := GitOptions([]string{"-C", "", "-c", "-C", "--git-dir", "--work-tree", "--super-prefix", "x", "--config-env", "k=v", "--other", "show"})
	if len(options) != 6 || options[0].Directory() == nil || *options[0].Directory() != "" || options[1].Directory() != nil || options[5].Value != nil || options[5].End() != 11 {
		t.Fatalf("option boundaries %v", options)
	}
	for _, o := range options {
		if o.DisablesHooks() {
			t.Errorf("unexpected hook option %+v", o)
		}
	}
}
