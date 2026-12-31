package unicodecanon_test

import (
	"encoding/json"
	"os"
	"testing"
	"unicode/utf8"

	"bbx-go/contracts/primitives/pathrules/unicodecanon"
)

func TestIdentifierScalarContract(t *testing.T) {
	var fixture struct {
		Unicode string
		Cases   []struct {
			Raw                 string
			Start, Continuation bool
		}
	}
	data, err := os.ReadFile("../../../../tests/fixtures/unicodeid.json")
	if err != nil {
		t.Fatal(err)
	}
	if err = json.Unmarshal(data, &fixture); err != nil {
		t.Fatal(err)
	}
	if fixture.Unicode != "16.0.0" || len(fixture.Cases) == 0 {
		t.Fatal("missing Python identifier reference")
	}
	for _, sample := range fixture.Cases {
		r, n := utf8.DecodeRuneInString(sample.Raw)
		if n == 0 || n != len(sample.Raw) {
			t.Fatalf("expect one scalar, got %q", sample.Raw)
		}
		if got := unicodecanon.IsIdentifierStart(r); got != sample.Start {
			t.Errorf("start %U = %t, want %t", r, got, sample.Start)
		}
		if got := unicodecanon.IsIdentifierContinue(r); got != sample.Continuation {
			t.Errorf("continuation %U = %t, want %t", r, got, sample.Continuation)
		}
	}
	for _, r := range []rune{-1, 0xd800, 0x110000} {
		if unicodecanon.IsIdentifierStart(r) || unicodecanon.IsIdentifierContinue(r) {
			t.Errorf("accepted invalid scalar %U", r)
		}
	}
}
