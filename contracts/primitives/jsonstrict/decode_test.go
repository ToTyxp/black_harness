package jsonstrict

import (
	"encoding/json"
	"errors"
	"io"
	"math"
	"math/big"
	"reflect"
	"strings"
	"testing"
	"testing/iotest"

	"bbx-go/vocab"
)

func TestStrictJSONContract(t *testing.T) {
	raw := `{"a":{},"消息":[true,null,1.25,"🎫"]}`
	value, err := Load([]byte(raw), "")
	want := map[string]any{"消息": []any{true, nil, 1.25, "🎫"}, "a": map[string]any{}}
	if err != nil || !reflect.DeepEqual(value, want) {
		t.Fatalf("object: %#v, %v", value, err)
	}
	for raw, expected := range map[string]any{
		`[{"\ud83d\ude42":"\ud83d\ude42"}]`:            []any{map[string]any{"🙂": "🙂"}},
		`"\\ud800"`:                                    `\ud800`,
		`["\"\\\/\b\f\n\r\t\u00e9"]`:                   []any{"\"\\/\b\f\n\r\té"},
		" \r\n\t[9223372036854775808,false,-2,1e-9]  ": []any{json.Number("9223372036854775808"), false, -2, 1e-9},
		"1E+2": 100.0, "[]": []any{},
	} {
		got, err := Read(strings.NewReader(raw))
		if err != nil || !reflect.DeepEqual(got, expected) {
			t.Errorf("%s: %#v %v, want %#v", raw, got, err, expected)
		}
	}
	if _, err := Read(iotest.ErrReader(io.ErrClosedPipe)); !errors.Is(err, io.ErrClosedPipe) {
		t.Errorf("read: %v", err)
	}
}

func TestInvalidDocuments(t *testing.T) {
	for _, raw := range []string{
		"", " \n", "\ufeff{}", "\xff\xfe{\x00}\x00", "\"\xc0\x80\"", "\"\xed\xa0\x80\"",
		`{"a":0,"\u0061":1}`, `[{"a":{"x":0,"x":1}}]`, `{"x":1,"x":2}`,
		"NaN", "-Infinity", "Infinity", `{"x":[1E999]}`, "-1.8e308",
		"1.", "01", "+1", "-.2", "1e+", "--1", "false true", "null\x00",
		`{"a":1,}`, "[1,]", "[,0]", `["a" "b"]`, "{3:null}", `{"x" true}`,
		`{"s":`, `{"s":[1,2}`, `{"s":false "b":0}`, `["unterminated]`,
		`"\u123x"`, `"\a"`, "\"a\nb\"", "\"x\x1fy\"", "\vnull", "{} garbage",
		`"\ud800"`, `"\udfff"`, `{"a":["before\ud800after"]}`, `[{"\udc00":1}]`, `{"a":{"\ud800":null}}`,
		`"\ud800\u0041"`, `"\ud800\u0x00"`, `{"\u123G":0}`, `"\`,
		strings.Repeat("[", maxDepth+1) + "1" + strings.Repeat("]", maxDepth+1),
		strings.Repeat("1", vocab.MaxIntegerDigits+1),
	} {
		var failure *StrictJSONError
		if _, err := Decode([]byte(raw)); !errors.As(err, &failure) || failure.Error() == "" {
			t.Errorf("expected strict failure for %.64q: %v", raw, err)
		}
	}
}

func TestWireErrors(t *testing.T) {
	for _, tc := range []struct{ in, phase, code, msg string }{
		{"[", "cli", "INVALID_JSON", "Expecting value: line 1 column 2 (char 1)"},
		{`[{"a":1,"a":2}]`, "mcp", "DUPLICATE_KEY", "Duplicate JSON key: a"},
		{`{"a":1,"a":2,}`, "mcp", "INVALID_JSON", "Illegal trailing comma before end of object: line 1 column 13 (char 12)"},
		{"1e999", "mcp", "INVALID_JSON", "Non-finite JSON number: 1e999"},
		{"\xff", "mcp", "INVALID_JSON", "'utf-8' codec can't decode byte 0xff in position 0: invalid start byte"},
		{"[\n\"中\" x]", "mcp", "INVALID_JSON", "Expecting ',' delimiter: line 2 column 5 (char 6)"},
	} {
		phase := tc.phase
		if phase == "cli" {
			phase = ""
		}
		_, err := Load([]byte(tc.in), phase)
		var failure *vocab.BbxError
		if !errors.As(err, &failure) || failure.ExitCode != 2 || failure.Code != tc.code || failure.Phase != tc.phase || failure.Message != tc.msg {
			t.Errorf("load %q: %#v", tc.in, err)
		}
	}
}

func TestLongMantissaAndFloatBoundaries(t *testing.T) {
	threshold := new(big.Int).Sub(new(big.Int).Lsh(big.NewInt(1), 1024), new(big.Int).Lsh(big.NewInt(1), 970))
	below := new(big.Int).Sub(threshold, big.NewInt(1))
	for raw, expected := range map[string]float64{
		"1.7976931348623157e308": math.MaxFloat64, "1e-999": 0, "0e" + strings.Repeat("9", 10000): 0,
		"1" + strings.Repeat("0", 10000) + "e-10000": 1, below.String() + ".9": math.MaxFloat64,
	} {
		if got, err := Decode([]byte(raw)); err != nil || got != expected {
			t.Errorf("decode %.40s: %v %v, expected %g", raw, got, err, expected)
		}
	}
	for _, raw := range []string{threshold.String() + ".0", "-0." + strings.Repeat("0", 10000) + "2e10309"} {
		if _, err := Decode([]byte(raw)); err == nil {
			t.Errorf("accepted overflow %.40s", raw)
		}
	}
}

func TestDecodeOrdered(t *testing.T) {
	raw := `{"z": 1, "a": [{"last": 2, "first": 3}, {}]}`
	value, err := DecodeOrdered([]byte(raw))
	want := Object{{"z", 1}, {"a", []any{Object{{"last", 2}, {"first", 3}}, Object{}}}}
	if err != nil || !reflect.DeepEqual(value, want) {
		t.Fatalf("ordered: %#v %v", value, err)
	}
	got, err := Marshal(value)
	if string(got) != raw || err != nil {
		t.Errorf("field order changed: %s %v", got, err)
	}
	if _, err := DecodeOrdered([]byte(`{"b":1,"\u0062":0}`)); err == nil {
		t.Error("ordered decoder dropped a duplicate key")
	}
}

func TestUTF8Diagnostics(t *testing.T) {
	for in, want := range map[string]string{
		"\xed\xa0\x80":  "byte 0xed in position 0: invalid continuation byte",
		"\xe2\x82":      "bytes in position 0-1: unexpected end of data",
		"\xf0\x9f\x99!": "bytes in position 0-2: invalid continuation byte",
		"\uFFFD\xff":    "byte 0xff in position 3: invalid start byte",
	} {
		if _, err := Decode([]byte(in)); err == nil || !strings.HasSuffix(err.Error(), want) {
			t.Errorf("decode %q: %v, want %q", in, err, want)
		}
	}
}

func TestDeferredUnicodeErrors(t *testing.T) {
	for _, tc := range []struct{ raw, code, message string }{
		{`{"a":1,"a":2,"b":"\ud800"}`, "DUPLICATE_KEY", "Duplicate JSON key: a"},
		{`{"a":1,"a":2,"\ud800":true}`, "DUPLICATE_KEY", "Duplicate JSON key: a"},
		{`"\ud800\ud800"`, "INVALID_JSON", "'utf-8' codec can't encode characters in position 0-1: surrogates not allowed"},
		{`"x\ud800\ud800\udc00"`, "INVALID_JSON", `'utf-8' codec can't encode character '\ud800' in position 1: surrogates not allowed`},
		{`["\ud800",]`, "INVALID_JSON", "Illegal trailing comma before end of array: line 1 column 10 (char 9)"},
	} {
		_, err := Load([]byte(tc.raw), "mcp")
		var failure *vocab.BbxError
		if !errors.As(err, &failure) || failure.Code != tc.code || failure.Message != tc.message {
			t.Errorf("%s: got %#v, want %s %s", tc.raw, err, tc.code, tc.message)
		}
	}
}

func TestCompensatingDecimalExponent(t *testing.T) {
	const span = 100000
	zeros := strings.Repeat("0", span)
	// Frozen Python loads_strict and dumps_strict results. A large exponent
	// can be almost entirely cancelled by the mantissa's decimal position.
	for _, tt := range []struct{ name, token, want string }{
		{"integer mantissa", "1" + zeros + "e-100000", "1.0"},
		{"fractional mantissa", "0." + zeros[:span-1] + "1e100000", "1.0"},
		{"negative", "-0." + zeros + "125E+100002", "-12.5"},
		{"ordinary fraction", "1200.001e-3", "1.200001"},
		{"underflow", "-1" + zeros + "e-100400", "-0.0"},
		{"zero", "-0.0e" + strings.Repeat("9", 32), "-0.0"},
		{"huge underflow", "-1" + zeros + "e-" + strings.Repeat("9", 32), "-0.0"},
		{"min subnormal", "5" + zeros + "e-100324", "5e-324"},
	} {
		t.Run(tt.name, func(t *testing.T) {
			decoded, err := Decode([]byte(tt.token))
			if _, ok := decoded.(float64); !ok || err != nil {
				t.Fatalf("expected float64, got %T, %.90v", decoded, err)
			}
			for _, value := range []any{decoded, json.Number(tt.token)} {
				got, err := Marshal(value)
				if err != nil || string(got) != tt.want {
					t.Errorf("%T got %.50q, %.90v, want %s", value, got, err, tt.want)
				}
			}
		})
	}
	for _, token := range []string{"2" + zeros + "e-99692", "0." + zeros + "1e" + strings.Repeat("9", 32)} {
		if _, err := Decode([]byte(token)); err == nil || err.Error() != "Non-finite JSON number: "+token {
			t.Errorf("lost original overflow token for %.12s", token)
		}
	}
}
