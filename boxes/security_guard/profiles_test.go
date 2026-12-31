package securityguard

import (
	"encoding/json"
	"maps"
	"os"
	"slices"
	"testing"

	"bbx-go/contracts/ports/guard"
)

func TestProtectedProfilesContract(t *testing.T) {
	t.Setenv("CODEX_HOME", "")
	data, err := os.ReadFile("../../tests/fixtures/guard_profiles.json")
	if err != nil {
		t.Fatal(err)
	}
	var f struct {
		Cases []struct {
			Role            string
			Roots, Readonly []string
			Direct          bool
		}
	}
	if err = json.Unmarshal(data, &f); err != nil {
		t.Fatal(err)
	}
	for _, tc := range f.Cases {
		p, err := ProtectedPathsForHost("/example", tc.Role)
		if err != nil || !p.Host || !p.ProtectSliceWorktrees || p.RequireDirectBBX != tc.Direct || !slices.Equal(slices.Sorted(maps.Keys(p.Roots)), tc.Roots) || !slices.Equal(slices.Sorted(maps.Keys(p.ReadonlyRoots)), tc.Readonly) {
			t.Fatalf("%s profile %+v %v", tc.Role, p, err)
		}
		t.Run(tc.Role+"/environment", func(t *testing.T) {
			extra := additionalCodexRoots(t)
			want := slices.Clone(tc.Roots)
			if tc.Role != "coordinator" {
				want = append(want, extra...)
				slices.Sort(want)
			}
			got, err := ProtectedPathsForHost("/example", tc.Role)
			if err != nil || !got.Host || !got.ProtectSliceWorktrees || got.RequireDirectBBX != tc.Direct ||
				!slices.Equal(slices.Sorted(maps.Keys(got.Roots)), want) || !slices.Equal(slices.Sorted(maps.Keys(got.ReadonlyRoots)), tc.Readonly) {
				t.Fatalf("%s profile with additional roots %+v, want %q, %v", tc.Role, got, want, err)
			}
		})
	}
	if _, err := ProtectedPathsForHost("/example", "unknown"); err == nil || err.Error() != "Invalid host role" {
		t.Fatal(err)
	}
	if _, err := ProtectedPathsForHost("/bad\x00", "locked"); err == nil {
		t.Fatal("invalid host path accepted")
	}
	if _, err := ProtectedPathsForTurn("/bad\x00", guard.TurnSandboxPolicy{Sandbox: "cow"}); err == nil {
		t.Fatal("invalid turn home accepted")
	}
	if _, err := ProtectedPathsForTurn("/example", guard.TurnSandboxPolicy{Sandbox: "unknown"}); err == nil {
		t.Fatal("invalid sandbox accepted")
	}
}

func TestPolicyRoots(t *testing.T) {
	policy := guard.TurnSandboxPolicy{Role: "review", Sandbox: "cow", CWD: "/checkout", WritableRoots: []string{"/checkout"}, DeniedRoots: []string{"/denied"}, Filesystem: map[string]string{"/none": "none", "/checkout/ro": "read", "/else": "read", "/checkout": "write"}}
	p, err := ProtectedPathsForTurn("/home", policy)
	if err != nil {
		t.Fatal(err)
	}
	policy.Filesystem["/none"] = "write"
	policy.WritableRoots[0] = "/"
	_, outside := p.ReadonlyRoots["/else"]
	_, readonly := p.ReadonlyRoots["/checkout/ro"]
	if !maps.Equal(p.Roots, flagSet("/denied", "/none")) || !readonly || outside || p.Turn.Filesystem["/none"] != "none" || p.Turn.WritableRoots[0] != "/checkout" {
		t.Fatalf("leaked mutation %+v", p)
	}
}
