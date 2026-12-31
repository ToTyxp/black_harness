package batchedits_test

import (
	"encoding/json"
	"reflect"
	"testing"

	b "bbx-go/contracts/primitives/batchedits"
)

func TestContextRanges(t *testing.T) {
	for raw, want := range map[string]b.ContextRef{
		"a": {Path: "a"}, "src/**/*.py": {Path: "src/**/*.py"},
		"src/a.py:2-2": {Path: "src/a.py", StartLine: ptr(2), EndLine: ptr(2)},
	} {
		got, err := b.ParseContextRef(raw)
		if err != nil || !reflect.DeepEqual(got, want) {
			t.Fatalf("ref %q: %+v, %v", raw, got, err)
		}
	}
	reads, err := b.ParseContextReads([]any{map[string]any{"path": "a", "start_line": 1, "end_line": json.Number("3")}}, false)
	if err != nil || !reflect.DeepEqual(reads, []b.ContextRead{{Path: "a", StartLine: 1, EndLine: 3}}) || reads[0].Validate() != nil {
		t.Fatalf("reads %+v, %v", reads, err)
	}
	if got, err := b.ParseContextReads([]any{}, true); err != nil || len(got) != 0 || got == nil {
		t.Fatalf("empty reads %v, %v", got, err)
	}
	for _, raw := range []any{nil, "a:", "a:1", "a:0-2", "a:01-2", "a:1-+2", "a:2-1", "a:1-2:3-4", "a:1-", "*.py:1-2"} {
		if _, err := b.ParseContextRef(raw); err == nil {
			t.Fatalf("accepted %v", raw)
		}
	}
	if err := (b.ContextRef{Path: "a:1-2"}).Validate(); err == nil || err.Error() != "Expected a path without a line suffix" {
		t.Fatalf("accepted embedded range: %v", err)
	}
	for _, raw := range []any{nil, []any{}, []any{nil}, []any{map[string]any{"path": "a"}}, []any{map[string]any{"path": "a", "start_line": 1, "end_line": 2, "extra": true}}} {
		if _, err := b.ParseContextReads(raw, false); err == nil {
			t.Fatalf("accepted %v", raw)
		}
	}
	for _, start := range []any{nil, true, 0, 3, 1.0, "1", json.Number("1.0"), json.Number("9999999999999999999999")} {
		if _, err := b.ParseContextReads([]any{map[string]any{"path": "a", "start_line": start, "end_line": 2}}, false); err == nil {
			t.Fatalf("accepted start %#v", start)
		}
	}
}

func TestSharedPathRules(t *testing.T) {
	for _, path := range []string{"", " ", "../x", "/abs", "./x", "src//x", ".Git/HEAD", "a/.JJ/b", ".task-tmp/x", "a\\b"} {
		if _, err := b.ParseContextRef(path); err == nil {
			t.Errorf("context ref accepted %q", path)
		}
		if _, err := b.ParseContextReads([]any{map[string]any{"path": path, "start_line": 1, "end_line": 2}}, false); err == nil {
			t.Errorf("read accepted %q", path)
		}
		if _, err := b.ParseBatchEdits([]any{map[string]any{"path": path, "op": "delete"}}, false); err == nil {
			t.Errorf("edit accepted %q", path)
		}
	}
}
