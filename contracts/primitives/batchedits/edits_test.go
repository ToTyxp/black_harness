package batchedits_test

import (
	"encoding/json"
	"maps"
	"os"
	"reflect"
	"slices"
	"strings"
	"testing"

	b "bbx-go/contracts/primitives/batchedits"
)

func ptr[T any](x T) *T { return &x }

func snapshot(text map[string]string) map[string][]byte {
	files := make(map[string][]byte)
	for k, v := range text {
		files[k] = []byte(v)
	}
	return files
}

func TestBatchEditsContract(t *testing.T) {
	f, err := os.Open("../../../tests/fixtures/batchedits.json")
	if err != nil {
		t.Fatal(err)
	}
	defer f.Close()
	var fixture struct {
		Baseline string
		Cases    []struct {
			Name          string
			Files, Result map[string]string
			Edits         []any
			ParseError    string `json:"parse_error"`
			ApplyError    string `json:"apply_error"`
		}
	}
	decoder := json.NewDecoder(f)
	decoder.UseNumber()
	if err := decoder.Decode(&fixture); err != nil {
		t.Fatal(err)
	}
	if fixture.Baseline != "34b70c13aa33e8052f001f2d97695b91aea87f88" || len(fixture.Cases) != 3 {
		t.Fatalf("unexpected batch edit reference: %+v", fixture)
	}
	for _, tc := range fixture.Cases {
		t.Run(tc.Name, func(t *testing.T) {
			edits, err := b.ParseBatchEdits(tc.Edits, false)
			if tc.ParseError != "" {
				if err == nil || err.Error() != tc.ParseError || edits != nil {
					t.Fatalf("expected %q, got %+v, %v", tc.ParseError, edits, err)
				}
				return
			}
			if err != nil {
				t.Fatal(err)
			}
			files := snapshot(tc.Files)
			for range 2 {
				result, err := b.ApplyBatchEdits(files, edits)
				if !reflect.DeepEqual(files, snapshot(tc.Files)) {
					t.Fatalf("base changed: %q", files)
				}
				if tc.ApplyError != "" {
					if err == nil || err.Error() != tc.ApplyError || result != nil {
						t.Fatalf("expected %q, got %q, %v", tc.ApplyError, result, err)
					}
				} else if err != nil || !reflect.DeepEqual(result, snapshot(tc.Result)) {
					t.Fatalf("expected %q, got %q, %v", tc.Result, result, err)
				}
				slices.Reverse(edits)
			}
		})
	}
}

func TestSchemaAndWireRoundTrip(t *testing.T) {
	all := b.BatchEditItemSchema(true)
	inline := b.BatchEditItemSchema(false)
	if !reflect.DeepEqual(all["required"], []string{"op", "path", "old", "new", "from_path", "start_line", "end_line"}) ||
		!reflect.DeepEqual(inline["required"], []string{"op", "path"}) || inline["additionalProperties"] != false ||
		!reflect.DeepEqual(inline["properties"], all["properties"]) {
		t.Fatalf("unexpected schema: %+v, %+v", all, inline)
	}
	props := all["properties"].(map[string]any)
	if !reflect.DeepEqual(props["op"].(map[string]any)["enum"], []string{"create", "replace", "edit", "delete", "rename"}) ||
		props["start_line"].(map[string]any)["minimum"] != 1 ||
		!reflect.DeepEqual(props["new"].(map[string]any)["type"], []string{"string", "null"}) {
		t.Fatalf("unexpected properties: %v", props)
	}
	edits, err := b.ParseBatchEdits([]any{
		map[string]any{"path": "dst", "op": "rename", "from_path": "src"},
		map[string]any{"path": "empty", "op": "create", "new": ""},
		map[string]any{"path": "remove", "op": "delete"},
		map[string]any{"path": "text", "op": "edit", "old": "z", "new": ""},
		map[string]any{"path": "text", "op": "edit", "old": "a", "new": "字z"},
	}, false)
	if err != nil {
		t.Fatal(err)
	}
	encoded, err := json.Marshal(edits)
	if err != nil {
		t.Fatal(err)
	}
	var raw []any
	if err := json.Unmarshal(encoded, &raw); err != nil {
		t.Fatal(err)
	}
	row := raw[0].(map[string]any)
	if len(row) != 7 || row["old"] != nil || row["from_path"] != "src" {
		t.Fatalf("missing explicit nulls: %s", encoded)
	}
	parsed, err := b.ParseBatchEdits(raw, false)
	if err != nil || !reflect.DeepEqual(parsed, edits) {
		t.Fatalf("round trip: %v, %v", parsed, err)
	}
	base := map[string][]byte{"src": {0xff}, "remove": {0x80}, "text": []byte("a\r\nz"), "keep": []byte("x")}
	result, err := b.ApplyBatchEdits(base, parsed)
	want := map[string][]byte{"dst": {0xff}, "empty": {}, "text": []byte("字z\r\n"), "keep": []byte("x")}
	if err != nil || !reflect.DeepEqual(result, want) {
		t.Fatalf("result %q, %v", result, err)
	}
	result["dst"][0] = 0
	result["keep"][0] = 0
	if base["src"][0] != 0xff || string(base["text"]) != "a\r\nz" || string(base["keep"]) != "x" || len(base) != 4 {
		t.Fatalf("base mutated: %q", base)
	}
}

func TestOriginalDiagnosticOrder(t *testing.T) {
	if _, err := b.ParseContextRef(".Git/qu'ote"); err == nil || err.Error() != "Invalid file path: \".Git/qu'ote\"" {
		t.Fatalf("metadata path formatting: %v", err)
	}
	for want, row := range map[string]map[string]any{
		"Invalid batch edit operation":               {"op": "add", "path": "bad", "old": 3},
		"Only edit without old accepts a line range": {"op": "edit", "path": "x", "start_line": 1, "end_line": 1, "old": 1, "new": "X"},
		"delete does not accept new":                 {"op": "delete", "path": "a", "new": 1},
		"Only edit accepts old":                      {"op": "replace", "path": "a", "old": 1, "new": "z"},
		"Invalid file path: '\\x1c'":                 {"op": "delete", "path": "\x1c"},
	} {
		if _, err := b.ParseBatchEdits([]any{row, nil}, false); err == nil || err.Error() != want {
			t.Fatalf("%v: got %v, want %q", row, err, want)
		}
	}
}

func TestParseRejectsMalformedAndConflictingEdits(t *testing.T) {
	if empty, err := b.ParseBatchEdits([]any{}, true); err != nil || len(empty) != 0 || empty == nil {
		t.Fatalf("%v %v", empty, err)
	}
	for _, raw := range []any{nil, []any{}, map[string]any{}, []any{nil}, []any{map[string]any{"op": "create"}}} {
		if _, err := b.ParseBatchEdits(raw, false); err == nil {
			t.Fatalf("accepted invalid edits: %v", raw)
		}
	}
	for _, row := range []map[string]any{
		{"op": "delete", "new": 1}, {"op": "replace", "old": 1, "new": "z"}, {"op": "add"}, {"op": "create"}, {"op": "create", "old": "", "new": "x"}, {"op": "create", "new": "\xff"},
		{"op": "replace"}, {"op": "replace", "new": 1}, {"op": "replace", "new": "\x00"}, {"op": "replace", "old": "a", "new": "b"},
		{"op": "edit", "new": "x"}, {"op": "edit", "old": "", "new": "x"}, {"op": "edit", "old": "a", "new": "a"},
		{"op": "edit", "old": "a"}, {"op": "edit", "old": 1, "new": "x"}, {"op": "edit", "old": "a\x00", "new": "x"},
		{"op": "delete", "new": ""}, {"op": "delete", "from_path": "y"}, {"op": "delete", "typo": true},
		{"op": "rename"}, {"op": "rename", "from_path": "X"}, {"op": "rename", "from_path": ".git/HEAD"},
		{"op": "rename", "from_path": true},
	} {
		row["path"] = "x"
		if _, err := b.ParseBatchEdits([]any{row}, false); err == nil {
			t.Fatalf("accepted: %v", row)
		}
	}
	for _, changes := range []map[string]any{
		{"start_line": nil}, {"end_line": nil}, {"start_line": 0}, {"start_line": -1}, {"start_line": true},
		{"end_line": false}, {"start_line": 1.0}, {"end_line": "2"}, {"start_line": 3}, {"old": "a"}, {"old": ""},
		{"path": "*.py"}, {"new": nil}, {"new": "\x00"}, {"new": "\xff"}, {"from_path": "b"}, {"op": "replace"},
		{"op": "create"}, {"op": "delete", "new": nil}, {"op": "rename", "new": nil, "from_path": "b"},
	} {
		row := map[string]any{"op": "edit", "path": "a", "start_line": 1, "end_line": 2, "new": "x"}
		maps.Copy(row, changes)
		if _, err := b.ParseBatchEdits([]any{row}, false); err == nil {
			t.Fatalf("accepted range: %v", row)
		}
	}
	replace := b.BatchEdit{Op: "replace", Path: "a", New: ptr("all")}
	rename := b.BatchEdit{Op: "rename", Path: "b", FromPath: ptr("a")}
	for _, first := range []b.BatchEdit{replace, rename} {
		for _, next := range []b.BatchEdit{
			replace, rename, {Op: "delete", Path: "A"}, {Op: "create", Path: "a", New: ptr("")},
			{Op: "edit", Path: "a", Old: ptr("x"), New: ptr("y")},
			{Op: "rename", Path: "a", FromPath: ptr("b")}, {Op: "rename", Path: "c", FromPath: ptr("a")},
		} {
			for _, batch := range [][]b.BatchEdit{{first, next}, {next, first}} {
				if err := b.ValidateBatchEdits(batch); err == nil || !strings.Contains(err.Error(), "Conflicting") {
					t.Fatalf("expected conflict for %v, got %v", batch, err)
				}
			}
		}
	}
}

func TestRangesAndReplacements(t *testing.T) {
	for _, ending := range []string{"\r\n", "\n", "\r", ""} {
		tail := "next"
		if ending == "" {
			tail = ""
		}
		for _, replacement := range []string{"new", "new\n", "new\r", "new\r\n", "", "one\ntwo"} {
			expected := replacement
			if replacement == "new" || replacement == "one\ntwo" {
				expected += ending
			}
			got, err := b.ApplyBatchEdits(snapshot(map[string]string{"a": "first\nold" + ending + tail}),
				[]b.BatchEdit{{Op: "edit", Path: "a", New: &replacement, StartLine: ptr(2), EndLine: ptr(2)}})
			if err != nil || string(got["a"]) != "first\n"+expected+tail {
				t.Fatalf("%q + %q: got %q, %v", ending, replacement, got, err)
			}
		}
	}
	got, err := b.ApplyBatchEdits(snapshot(map[string]string{"empty": "", "text": "before\r\n", "clear": "x", "lines": "x\r\n\n"}), []b.BatchEdit{
		{Op: "replace", Path: "empty", New: ptr("字\n")}, {Op: "replace", Path: "text", New: ptr("after")},
		{Op: "replace", Path: "clear", New: ptr("")}, {Op: "edit", Path: "lines", StartLine: ptr(1), EndLine: ptr(2), New: ptr("")},
	})
	want := snapshot(map[string]string{"empty": "字\n", "text": "after", "clear": "", "lines": ""})
	if err != nil || !reflect.DeepEqual(got, want) {
		t.Fatalf("expected %q, got %q, %v", want, got, err)
	}
}

func TestUTF8Diagnostics(t *testing.T) {
	for data, want := range map[string]string{
		"a\xe2\x82":    "'utf-8' codec can't decode bytes in position 1-2: unexpected end of data",
		"abc\xe2\x82x": "'utf-8' codec can't decode bytes in position 3-4: invalid continuation byte",
		"\ufffd\xe2x":  "'utf-8' codec can't decode byte 0xe2 in position 3: invalid continuation byte",
	} {
		_, err := b.ApplyBatchEdits(map[string][]byte{"a": []byte(data)}, []b.BatchEdit{{Op: "replace", Path: "a", New: ptr("z")}})
		if err == nil || err.Error() != want {
			t.Fatalf("expected %q, got %v", want, err)
		}
	}
}

func TestFailureDoesNotPublishPartialEdits(t *testing.T) {
	original := map[string]string{"a": "a\r\nb\n", "bin": "\xff", "nul": "x\x00", "pair": "ab", "empty": ""}
	base := snapshot(original)
	first := b.BatchEdit{Op: "edit", Path: "a", New: ptr("changed"), StartLine: ptr(1), EndLine: ptr(1)}
	for _, tc := range []struct {
		want  string
		edits []b.BatchEdit
	}{
		{"Empty batch delta", nil},
		{"Invalid batch edit operation", []b.BatchEdit{{Op: "unknown", Path: "a"}}},
		{"Destination exists: a", []b.BatchEdit{{Op: "create", Path: "a", New: ptr("x")}}},
		{"Destination exists: a", []b.BatchEdit{{Op: "rename", Path: "a", FromPath: ptr("bin")}}},
		{"Missing file: missing", []b.BatchEdit{{Op: "rename", Path: "b", FromPath: ptr("missing")}}},
		{"Missing file: missing", []b.BatchEdit{{Op: "delete", Path: "missing"}}},
		{"'utf-8' codec can't decode byte 0xff in position 0: invalid start byte", []b.BatchEdit{{Op: "create", Path: "other", New: ptr("ok")}, {Op: "replace", Path: "bin", New: ptr("x")}}},
		{"Cannot edit binary data", []b.BatchEdit{{Op: "replace", Path: "nul", New: ptr("x")}}},
		{"Line range out of bounds in empty", []b.BatchEdit{{Op: "edit", Path: "empty", New: ptr("x"), StartLine: ptr(1), EndLine: ptr(1)}}},
		{"Line range out of bounds in a", []b.BatchEdit{first, {Op: "edit", Path: "a", New: ptr("x"), StartLine: ptr(2), EndLine: ptr(3)}}},
		{"Overlapping batch edit anchors", []b.BatchEdit{first, {Op: "edit", Path: "a", Old: ptr("\r\n"), New: ptr("\n")}}},
		{"Missing or ambiguous anchor in a", []b.BatchEdit{{Op: "delete", Path: "bin"}, {Op: "edit", Path: "a", Old: ptr("missing"), New: ptr("y")}}},
		{"Unchanged edit in empty", []b.BatchEdit{{Op: "replace", Path: "empty", New: ptr("")}}},
		{"Unchanged edit in a", []b.BatchEdit{first, {Op: "edit", Path: "a", New: ptr("b"), StartLine: ptr(2), EndLine: ptr(2)}}},
		{"Empty file delta in pair", []b.BatchEdit{{Op: "edit", Path: "pair", Old: ptr("a"), New: ptr("")}, {Op: "edit", Path: "pair", Old: ptr("b"), New: ptr("ab")}}},
	} {
		got, err := b.ApplyBatchEdits(base, tc.edits)
		if err == nil || err.Error() != tc.want || got != nil || !reflect.DeepEqual(base, snapshot(original)) {
			t.Fatalf("expected atomic %q, got %q, %v; base %q", tc.want, got, err, base)
		}
	}
}
