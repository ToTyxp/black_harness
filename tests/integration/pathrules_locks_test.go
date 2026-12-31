package integration

import (
	"encoding/json"
	"os"
	"slices"
	"testing"

	"bbx-go/contracts/primitives/pathrules"
)

func TestPathRulesLockProtection(t *testing.T) {
	var fixture struct {
		Baseline string
		Cases    []struct {
			Name          string
			Protect, Hits []string
		}
	}
	data, err := os.ReadFile("../fixtures/pathrules_locks.json")
	if err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(data, &fixture); err != nil {
		t.Fatal(err)
	}
	if fixture.Baseline != "34b70c13aa33e8052f001f2d97695b91aea87f88" || len(fixture.Cases) == 0 {
		t.Fatal("missing original lock cases")
	}
	for _, tc := range fixture.Cases {
		for _, p := range []string{"docs", "Docs/other", "app/[[...slug]]/page.tsx", "pages/[id].ts", "pages/i.ts", "src/a>b", "app/a<b/[[...slug]]", "docs/a>\ufeff", "LIB/Q.ts", "src/api"} {
			want := slices.Contains(tc.Hits, p)
			if got, err := pathrules.MatchesPathGlobs(p, tc.Protect); err != nil || got != want {
				t.Errorf("%s protect %q: %v %v, want %v", tc.Name, p, got, err, want)
			}
		}
	}
}
