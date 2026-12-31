package pathrules

import (
	"slices"
	"strings"
	"testing"
)

func TestPathRulesContract(t *testing.T) {
	if Fold("É/Straße") != Fold("e\u0301/STRASSE") || Fold("x") == Fold("y") {
		t.Fatal("canonical aliases must share exactly one identity")
	}
	for _, p := range []string{".Git/config", "x/.JJ/y", "sub/.Task-Tmp"} {
		if !IsMetadataPath(p) {
			t.Errorf("metadata alias was missed: %q", p)
		}
	}
	if IsMetadataPath(".gitignore") || IsMetadataPath(".task-tmp2/r") {
		t.Fatal("ordinary files must remain available")
	}
	maximum := strings.Repeat(strings.Repeat("a", 255)+"/", 15) + strings.Repeat("é", 255)
	for _, p := range []string{"a", "app/[id]", maximum, strings.Repeat("ᾂ", 128)} {
		if path, err := RepoPath(p); err != nil || path != p {
			t.Errorf("valid path changed: %q => %q, %v", p, path, err)
		}
	}
	for _, p := range []string{"", "/", ".", "..", "x/..", "~x", "/a", "x/", "a//b", "a/./b", "a\x00b", "a\\b", "\xff", maximum + "/x", strings.Repeat("a", 256), strings.Repeat("ᾂ", 129)} {
		if _, err := RepoPath(p); err == nil {
			t.Errorf("accepted invalid path %q", p)
		}
	}
	for input, want := range map[string]string{
		"bad'/..":                     `"bad'/.."`,
		"a\n\r\t\x00\u200b\U000e0001": `'a\n\r\t\x00\u200b\U000e0001'`,
		"a\\b":                        `'a\\b'`,
	} {
		if _, err := RepoPath(input); err == nil || err.Error() != "Invalid repository-relative path "+want {
			t.Errorf("diagnostic: %v", err)
		}
	}
}

func TestPatternNormalizationAndLimits(t *testing.T) {
	raw := []string{" docs/ ", "pages/[id].*", "docs///", "\x1cx\x1f"}
	got, err := ScopePatterns(raw)
	if err != nil || !slices.Equal(got, []string{"docs/**", "pages/[id].*", "docs/**", "x"}) || raw[0] != " docs/ " {
		t.Errorf("got %q, %v input=%q", got, err, raw)
	}
	bounded := slices.Repeat([]string{strings.Repeat("ß", 128)}, 256)
	if _, err := ScopePatterns(bounded); err != nil {
		t.Fatal(err)
	}
	for _, patterns := range [][]string{append(bounded, "a"), slices.Repeat([]string{"x"}, 1025), {strings.Repeat(" ", 4097)}, {"a/../b"}, {"/"}} {
		if _, err := ScopePatterns(patterns); err == nil {
			t.Errorf("accepted invalid set of size %d", len(patterns))
		}
	}
}
