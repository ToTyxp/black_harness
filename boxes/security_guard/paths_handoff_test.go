package securityguard_test

import (
	"testing"

	securityguard "bbx-go/boxes/security_guard"
	"bbx-go/contracts/primitives/pathrules"
)

func TestGuardPathsHandoff(t *testing.T) {
	patterns, err := securityguard.NormalizeProtectedGlobs([]string{"FoO/**", "foo/**", "[ß].txt"})
	if err != nil {
		t.Fatal(err)
	}
	for path, want := range map[string]bool{"FOO/x": true, "other/x": false, "ß.txt": true, "x.txt": false} {
		got, err := pathrules.MatchesPathGlobs(path, patterns)
		if err != nil || got != want {
			t.Errorf("%q with %v: %v, %v", path, patterns, got, err)
		}
	}
}
