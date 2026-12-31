package integration

import (
	"encoding/json"
	"errors"
	"os"
	"testing"

	"bbx-go/contracts/primitives/jsonstrict"
	"bbx-go/vocab"
)

func TestStrictJSONWireErrors(t *testing.T) {
	data, err := os.ReadFile("../fixtures/jsonstrict.json")
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Cases []struct {
			Raw, Canonical, Phase, Code, Message string
			Exit                                 int
		}
	}
	if err := json.Unmarshal(data, &fixture); err != nil || len(fixture.Cases) == 0 {
		t.Fatalf("fixture: %v", err)
	}
	for _, tc := range fixture.Cases {
		got, err := jsonstrict.Load([]byte(tc.Raw), tc.Phase)
		if tc.Code != "" {
			var e *vocab.BbxError
			if !errors.As(err, &e) || e.Code != tc.Code || e.Phase != tc.Phase || e.ExitCode != tc.Exit || e.Message != tc.Message {
				t.Errorf("raw %q: got %#v, want %+v", tc.Raw, err, tc)
			}
			continue
		}
		if err != nil {
			t.Fatal(err)
		}
		out, err := jsonstrict.MarshalWith(got, jsonstrict.Options{SortKeys: true, Separators: &[2]string{",", ":"}})
		if err != nil || string(out) != tc.Canonical {
			t.Errorf("raw %q: %s, %v", tc.Raw, out, err)
		}
	}
}
