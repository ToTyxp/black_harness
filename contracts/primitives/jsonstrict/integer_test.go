package jsonstrict_test

import (
	"encoding/json"
	"errors"
	"strings"
	"testing"

	"bbx-go/contracts/primitives/jsonstrict"
	"bbx-go/vocab"
)

func TestIntegerWireRoundTrip(t *testing.T) {
	type payload struct {
		Limit vocab.Integer `json:"limit"`
	}
	compact := jsonstrict.Options{Separators: &[2]string{",", ":"}}
	for _, token := range []string{"-0", "0", "1", "-1", "9007199254740993", "9223372036854775807", "9223372036854775808", "-9223372036854775809", "18446744073709551616", "1" + strings.Repeat("0", 309), strings.Repeat("9", vocab.MaxIntegerDigits), "-" + strings.Repeat("9", vocab.MaxIntegerDigits)} {
		want := token
		if token == "-0" {
			want = "0"
		}
		raw, err := jsonstrict.Decode([]byte(token))
		if err != nil {
			t.Fatal(err)
		}
		n, ok := jsonstrict.IntegerValue(raw)
		if !ok || n.String() != want {
			t.Fatalf("integer %.24q: %v %t", token, n, ok)
		}
		wire := jsonstrict.WireInteger(n)
		if wire != raw {
			t.Fatalf("wire changed type or precision for %.24q: %T -> %T", token, raw, wire)
		}
		encoded, err := jsonstrict.MarshalWith(map[string]any{"limit": wire}, compact)
		if err != nil || string(encoded) != "{\"limit\":"+want+"}" {
			t.Fatalf("map encoding %.24q: %v", encoded, err)
		}
		var decoded payload
		if err := json.Unmarshal(encoded, &decoded); err != nil || decoded.Limit != n {
			t.Fatalf("typed decode %.24q: %v", token, err)
		}
		typed, err := json.Marshal(decoded)
		if err != nil || string(typed) != string(encoded) {
			t.Fatalf("typed encode %.24q: %v", typed, err)
		}
		result, err := jsonstrict.Load(typed, "cli")
		if err != nil || result.(map[string]any)["limit"] != raw {
			t.Fatalf("wire reload %.24q: %v", token, err)
		}
	}
}

func TestIntegerWireRejections(t *testing.T) {
	long := strings.Repeat("9", vocab.MaxIntegerDigits+1)
	for _, in := range []any{nil, false, "1", 1.0, json.Number("-0.0"), json.Number("1e3"), json.Number("01"), json.Number(long)} {
		if n, ok := jsonstrict.IntegerValue(in); ok || n != (vocab.Integer{}) {
			t.Errorf("noninteger %T accepted", in)
		}
	}
	for _, raw := range []string{long, "-" + long} {
		_, err := jsonstrict.Load([]byte(raw), "mcp")
		var problem *vocab.BbxError
		if !errors.As(err, &problem) || problem.Code != "INVALID_JSON" || problem.Phase != "mcp" || problem.ExitCode != 2 ||
			!strings.Contains(problem.Message, "Exceeds the limit") {
			t.Errorf("wrong wire error: %v", err)
		}
	}
	type optional struct {
		Count *vocab.Integer `json:"count,omitempty"`
	}
	var dst optional
	if err := json.Unmarshal([]byte(`{"count":null}`), &dst); err != nil || dst.Count != nil {
		t.Fatal("null optional", err)
	}
	raw, err := json.Marshal(dst)
	if err != nil || string(raw) != "{}" {
		t.Fatal("absent optional", err)
	}
	if err := json.Unmarshal([]byte(`{"count":0}`), &dst); err != nil || dst.Count == nil || *dst.Count != (vocab.Integer{}) {
		t.Fatal("explicit zero", err)
	}
	if err := json.Unmarshal([]byte(`{"count":"1"}`), &dst); err == nil {
		t.Error("quoted integer accepted")
	}
}
