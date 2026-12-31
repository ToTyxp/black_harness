package jsonstrict

import (
	"encoding/json"
	"errors"
	"math"
	"strings"
	"testing"

	"bbx-go/vocab"
)

func TestWireFormat(t *testing.T) {
	obj := Object{{"消息", []any{true, nil, 1.25, "🎫"}}, {"a", map[string]any{}}}
	data, err := Marshal(obj)
	if err != nil || string(data) != `{"\u6d88\u606f": [true, null, 1.25, "\ud83c\udfab"], "a": {}}` {
		t.Fatalf("defaults: %s %v", data, err)
	}
	compact := Options{SortKeys: true, Separators: &[2]string{",", ":"}}
	data, err = MarshalWith(obj, compact)
	if err != nil || string(data) != `{"a":{},"消息":[true,null,1.25,"🎫"]}` || obj[0].Key != "消息" {
		t.Errorf("compact: %s %v, input: %v", data, err, obj)
	}
	indent := "  "
	data, err = MarshalWith(obj, Options{Indent: &indent, EnsureASCII: true})
	if err != nil || string(data) != `{
  "\u6d88\u606f": [
    true,
    null,
    1.25,
    "\ud83c\udfab"
  ],
  "a": {}
}` {
		t.Errorf("indented: %s %v", data, err)
	}
}

func TestScalarEncoding(t *testing.T) {
	for _, tc := range []struct {
		input    any
		expected string
	}{
		{[]float64{1.0, 1e-5, 1e-4, 1e15, 1e16, math.Copysign(0, -1), 0}, `[1.0, 1e-05, 0.0001, 1000000000000000.0, 1e+16, -0.0, 0.0]`},
		{[]string{"<>&/", "\x7f", "消息", "\x01"}, `["<>&/", "\u007f", "\u6d88\u606f", "\u0001"]`},
		{"\"\\\b\f\n\r\t", `"\"\\\b\f\n\r\t"`},
		{[]any{json.Number("9223372036854775808"), false, -2, json.Number("1e-9")}, `[9223372036854775808, false, -2, 1e-09]`},
		{map[string]any{"true": []map[string]string{{"1": "yes"}}, "null": nil, "1": uint64(1)}, `{"1": 1, "null": null, "true": [{"1": "yes"}]}`},
		{[2][]int{{1}, {}}, `[[1], []]`},
	} {
		out, err := Marshal(tc.input)
		if err != nil || string(out) != tc.expected {
			t.Errorf("marshal %#v: %s %v, want %s", tc.input, out, err, tc.expected)
		}
	}
}

func TestUnencodableValues(t *testing.T) {
	type key string
	invalidScalar := "\xed\xa0\x80"
	cycle := map[string]any{}
	cycle["cycle"] = cycle
	for i, value := range []any{
		invalidScalar, map[string]any{invalidScalar: 1}, map[string]any{"a": []any{invalidScalar}},
		math.NaN(), math.Inf(1), math.Inf(-1), map[int]string{1: "1"}, map[any]int{true: 1, "true": 2},
		map[any]int{nil: 1}, map[any]int{key("same"): 1, "same": 2},
		Object{{"a", true}, {"a", nil}}, json.Number("NaN"), json.Number("true"), json.Number("1e999"), json.Number(strings.Repeat("1", vocab.MaxIntegerDigits+1)),
		struct{}{}, cycle,
	} {
		for _, ascii := range []bool{true, false} {
			var invalid *StrictJSONError
			data, err := MarshalWith(value, Options{EnsureASCII: ascii})
			if data != nil || !errors.As(err, &invalid) {
				t.Errorf("case %d ascii=%v: got %.64q %v", i, ascii, data, err)
			}
		}
	}
	bad := "\xff"
	if _, err := MarshalWith([]string{"x"}, Options{Indent: &bad}); err == nil {
		t.Error("accepted non-UTF8 indentation")
	}
}

func TestJSONNumberIsOneToken(t *testing.T) {
	if raw, err := Marshal(json.Number("-0")); err != nil || string(raw) != "0" {
		t.Errorf("integer negative zero: %s %v", raw, err)
	}
	for _, s := range []string{"1 ", "", "false", "1 2", "+"} {
		if _, err := Marshal(json.Number(s)); err == nil {
			t.Errorf("accepted number %q", s)
		}
	}
}

func TestBytesAreNotArrays(t *testing.T) {
	for _, input := range []any{[]byte("test"), map[string]any{"payload": []byte{0xff}}} {
		if _, err := Marshal(input); err == nil || err.Error() != "Object of type bytes is not JSON serializable" {
			t.Errorf("unexpected byte string result: %v", err)
		}
	}
}
