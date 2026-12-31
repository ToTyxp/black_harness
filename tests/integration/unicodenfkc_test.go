package integration

import (
	"testing"

	"bbx-go/contracts/primitives/pathrules"
	"bbx-go/contracts/primitives/pathrules/unicodecanon"
)

func TestIdentifierAndPathNormalization(t *testing.T) {
	raw := "Ａ\u030a"
	if got := unicodecanon.NFKC(raw); got != "Å" {
		t.Errorf("identifier compatibility mapping %q", got)
	}
	if got := pathrules.Fold(raw); got != "ａ\u030a" || got == pathrules.Fold("Å") {
		t.Errorf("ownership fold changed: %q", got)
	}
}
