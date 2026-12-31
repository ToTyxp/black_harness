package pathrules

import "testing"

func TestLiteralTarget(t *testing.T) {
	for p, want := range map[string]bool{"**": false, "src/": false, "*.go": true, "dir/*": false, "page/[id]": true} {
		if got := scope(t, p)[0].IsLiteralTarget(); got != want {
			t.Errorf("%q: got %v, want %v", p, got, want)
		}
	}
}
