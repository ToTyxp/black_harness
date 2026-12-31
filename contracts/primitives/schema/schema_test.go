package schema

import (
	"slices"
	"strings"
	"testing"
)

func TestSchemaContract(t *testing.T) {
	input := map[string]any{"a": 1, "b": 2}
	obj, err := CheckKeys(input, []string{"a"}, "root", "b")
	if err != nil || obj["b"] != 2 {
		t.Fatalf("required and optional fields: %v %v", obj, err)
	}
	obj["a"] = 3
	if input["a"] != 3 {
		t.Fatal("check_keys must return the same object")
	}
	for _, bad := range []any{[]any{}, map[string]any{}, input, map[string]any{"a\x00": 1}} {
		if _, err := CheckKeys(bad, []string{"a"}, "root"); err == nil {
			t.Errorf("accepted %#v", bad)
		}
	}
	if _, err := CheckKeys(map[string]any{"a\x00": 1}, []string{"a\x00"}, "root"); err == nil || !strings.Contains(err.Error(), "'a\\x00'") {
		t.Errorf("required null byte: %v", err)
	}
	keys := []string{"b", "a", "a"}
	_, err = CheckKeys(map[string]any{"d": 1}, keys, "root", "c")
	if err == nil || err.Error() != "Invalid root: expected ['a', 'b'], optional ['c']" || keys[0] != "b" {
		t.Errorf("wrong key order or mutated caller: %v %v", err, keys)
	}
	if got := keyList([]string{"a'b", "a\"b"}); got != "['a\"b', \"a'b\"]" {
		t.Errorf("quoted keys: %s", got)
	}
}

func TestStringValidation(t *testing.T) {
	for _, bad := range []any{nil, 1, "", " x", "x ", "\u3000x", "a\x00b", "\x1ca"} {
		if _, err := NonEmptyStr(bad, "name"); err == nil || err.Error() != "Invalid name: expected trimmed non-empty string" {
			t.Errorf("name %#v: %v", bad, err)
		}
		if _, err := StrTuple([]any{"a", "a", bad}, "items"); err == nil || err.Error() != "Invalid items[]: expected trimmed non-empty string" {
			t.Errorf("item %#v: %v", bad, err)
		}
	}
	values := []string{"消息", "a b"}
	items, err := StrTuple(values, "items")
	if err != nil || !slices.Equal(items, values) {
		t.Fatalf("tuple: %v %v", items, err)
	}
	values[0] = "changed"
	if items[0] != "消息" {
		t.Fatal("mutable input aliases the result")
	}
	for _, bad := range []any{"a", []any{}, []any{"x", "x"}} {
		if _, err := StrTuple(bad, "items"); err == nil {
			t.Errorf("accepted %#v", bad)
		}
	}
}

func TestKeyDiagnosticEscapes(t *testing.T) {
	_, err := CheckKeys(map[string]any{}, []string{"\v\a\f\b", "x\"y", "a'b", "z'\""}, "root", "\x00\x7f\u0080\u00a0\u2028\U000f0012", "\\a", "\n\t\r")
	want := `Invalid root: expected ['\x0b\x07\x0c\x08', "a'b", 'x"y', 'z\'"'], optional ['\x00\x7f\x80\xa0\u2028\U000f0012', '\n\t\r', '\\a']`
	if err == nil || err.Error() != want {
		t.Errorf("got %v, want %s", err, want)
	}
}
