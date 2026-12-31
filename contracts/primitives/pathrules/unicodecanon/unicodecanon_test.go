package unicodecanon_test

import (
	"encoding/json"
	"os"
	"strings"
	"testing"

	"bbx-go/contracts/primitives/pathrules/unicodecanon"
)

func TestUnicodeCanonContract(t *testing.T) {
	data, err := os.ReadFile("../../../../tests/fixtures/unicodecanon.json")
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Unicode string
		Cases   []struct {
			Input, NFD, NFC, CaseFold, Fold string
			Classes                         []int
		}
	}
	if err := json.Unmarshal(data, &fixture); err != nil {
		t.Fatal(err)
	}
	if fixture.Unicode != "16.0.0" || len(fixture.Cases) == 0 {
		t.Fatal("missing UCD 16.0.0 reference data")
	}
	for _, c := range fixture.Cases {
		if got := unicodecanon.NFD(c.Input); got != c.NFD {
			t.Errorf("NFD(%+q) = %+q, want %+q", c.Input, got, c.NFD)
		}
		if got := unicodecanon.NFC(c.Input); got != c.NFC {
			t.Errorf("NFC(%+q) = %+q, want %+q", c.Input, got, c.NFC)
		}
		if got := unicodecanon.CaseFold(c.Input); got != c.CaseFold {
			t.Errorf("casefold(%+q) = %+q, want %+q", c.Input, got, c.CaseFold)
		}
		if got := unicodecanon.CaseFold(unicodecanon.NFD(c.Input)); got != c.Fold {
			t.Errorf("fold(%+q) = %+q, want %+q", c.Input, got, c.Fold)
		}
		for i, r := range []rune(c.Input) {
			if got := unicodecanon.Combining(r); got != c.Classes[i] {
				t.Errorf("combining(%U) = %d, want %d", r, got, c.Classes[i])
			}
		}
	}
}

func TestExpansionCandidates(t *testing.T) {
	candidates := unicodecanon.ExpansionCandidates()
	var previous rune
	for _, r := range candidates {
		s := string(r)
		if r <= previous || (r >= 0xAC00 && r <= 0xD7A3) || (unicodecanon.NFD(s) == s && unicodecanon.CaseFold(s) == s) {
			t.Fatalf("unexpected candidate %U after %U", r, previous)
		}
		previous = r
	}
	for _, r := range "ßéﬃᾊ\U0001d15e" {
		if !strings.ContainsRune(candidates, r) {
			t.Errorf("missing %U", r)
		}
	}
}
