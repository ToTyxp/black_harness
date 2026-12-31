package runtimehook

import (
	"bbx-go/contracts/primitives/jsonstrict"
	"encoding/json"
	"os"
	"reflect"
	"testing"
)

func hookCases(t *testing.T, name string) []map[string]any {
	t.Helper()
	data, err := os.ReadFile("../../tests/fixtures/" + name + ".json")
	if err != nil {
		t.Fatal(err)
	}
	raw, err := jsonstrict.Decode(data)
	if err != nil {
		t.Fatal(err)
	}
	rows := raw.(map[string]any)["cases"].([]any)
	if len(rows) == 0 {
		t.Fatal("no hook cases")
	}
	result := make([]map[string]any, len(rows))
	for i, row := range rows {
		result[i] = row.(map[string]any)
	}
	return result
}

func TestHostOutputContract(t *testing.T) {
	for i, c := range hookCases(t, "hookdecode") {
		body, exit := UnwrapHostCommandOutput(c["raw"])
		obj, code := DecodeBBXResultJSON(c["raw"])
		got, err := json.Marshal([]any{body, exit, obj, code})
		if err != nil {
			t.Fatal(err)
		}
		decoded, err := jsonstrict.Decode(got)
		want := []any{c["body"], c["exit"], c["value"], c["ret"]}
		if err != nil || !reflect.DeepEqual(decoded, want) {
			t.Errorf("case %d %v, %v want %v", i, decoded, err, want)
		}
	}
}

func TestProcessEvidence(t *testing.T) {
	for _, tc := range []struct {
		raw  string
		code int
	}{
		{"Command exited with code -1.\nCommand output:\n{\"ok\":true}", -1},
		{`{"ok":true}`, 0}, {`{"ok":true,"evidence_incomplete":true}`, 1},
		{`{"ok":false,"exit_code":19}`, 19}, {`{"ok":false}`, 1},
	} {
		obj, raw := DecodeBBXResultJSON(tc.raw)
		process := 0
		if raw != nil {
			process = *raw
		}
		if got := PublicReceiptExitCode(obj, process); got != tc.code {
			t.Errorf("%s gives %d want %d", tc.raw, got, tc.code)
		}
	}
}
