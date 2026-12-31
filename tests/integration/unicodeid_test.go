package integration

import (
	"testing"

	"bbx-go/contracts/primitives/pathrules/unicodecanon"
)

func TestIdentifierSpellingAndEligibility(t *testing.T) {
	for _, tt := range []struct {
		raw, normalized string
		valid           bool
	}{
		{"℘９", "℘9", true}, {"Ａ\u030a", "Å", true}, {"＿a", "_a", false}, {"①a", "1a", false}, {"a·b", "a·b", true},
	} {
		legal := true
		for pos, r := range tt.raw {
			if pos == 0 && !unicodecanon.IsIdentifierStart(r) || pos > 0 && !unicodecanon.IsIdentifierContinue(r) {
				legal = false
			}
		}
		if got := unicodecanon.NFKC(tt.raw); got != tt.normalized || legal != tt.valid {
			t.Errorf("identifier %+q legal=%v normalized=%+q", tt.raw, legal, got)
		}
	}
}
