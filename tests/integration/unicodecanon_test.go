package integration

import (
	"encoding/json"
	"os"
	"testing"

	"bbx-go/contracts/primitives/pathrules/unicodecanon"
)

// Decomposition must precede case folding, including marks whose fold is a starter.
func TestUnicodeCanonPathSpelling(t *testing.T) {
	data, err := os.ReadFile("../fixtures/unicodecanon.json")
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Cases []struct{ Input, Fold string }
	}
	if err := json.Unmarshal(data, &fixture); err != nil {
		t.Fatal(err)
	}
	if len(fixture.Cases) == 0 {
		t.Fatal("no path spellings")
	}
	for _, c := range fixture.Cases {
		canonical := unicodecanon.NFC(c.Input)
		if got := unicodecanon.CaseFold(unicodecanon.NFD(canonical)); got != c.Fold {
			t.Errorf("normalized path %+q folded to %+q, want original path_rules.fold result %+q", canonical, got, c.Fold)
		}
	}
}
