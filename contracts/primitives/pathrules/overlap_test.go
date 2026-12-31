package pathrules

import (
	"strings"
	"testing"
)

func TestShortestWitness(t *testing.T) {
	name := strings.Repeat("a", 254) + "ß"
	composed := strings.Repeat("é", 255)
	suffix := strings.Repeat("b", 128)
	prefix := "d/" + strings.Repeat("a", 126)
	for _, tc := range []struct{ left, right, want string }{
		{"a/*", "b/*", ""}, {"src/*_a.py", "src/*_b.py", ""}, {"src/ab*", "src/*ba", "src/aba"},
		{"d/*", "d/*", "d/a"}, {"d/?.", "d/.?", ""}, {"src", "src/a.py", "src"}, {"src", "else/a.py", ""},
		{"d/a?", "d/ab/c", "d/ab"}, {"*.md", "README.md", ""}, {"dir/**", "dir", "dir"}, {"**", "**", "a"},
		{"d/é", "d/e\u0301", "d/e\u0301"}, {"d/a?", "d/xx", ""}, {"d/**", "d/*", "d/a"}, {"d/***", "d/***", "d/a"},
		{"d/??", "d/??", "d/ß"}, {"d/?é", "d/*é", "d/aé"}, {"d/*ff*", "d/*i*", "d/ﬃ"},
		{"d/*ᅡ*", "d/*ᄀ*", "d/가"}, {"d/*ᄀ*", "d/*ᆨ*", "d/각"}, {"d/*ᅡ*", "d/*ᆨ*", "d/각"},
		{"d/à\u0316*", "d/*", "d/à\u0316"}, {"d/??", "d/ᄀ?", "d/가"}, {"d/.?", "d/??", "d/.a"},
		{"d/a*s*", "d/a*f*", "d/afs"}, {"d/*", "d/*K*", "d/k"}, {"d/xx?", "d/y??", ""}, {"d/ᆨ?", "d/??", "d/ᆨa"},
		{"d/각?", "d/??", ""}, {"d/ᾂ", "d/*", "d/ἂι"}, {"d/a", "d/a", "d/a"},
		{"d/" + composed, "d/*", "d/" + composed}, {composed + "/a*", composed + "/*b", composed + "/ab"},
		{name, name, name}, {name, "**", name}, {"d/" + name, "d/*", "d/" + name}, {"d/*", "d/" + name + "/child", "d/" + name},
		{name + "/a*", name + "/*b", name + "/ab"}, {name + "/" + name, name + "/**", name + "/" + name},
		{prefix + "ss*", "d/*" + suffix, prefix + "ß" + suffix}, {prefix + "*ff*", "d/*i*" + suffix, prefix + "ﬃ" + suffix},
		{prefix + "ass*", "d/*" + suffix, ""}, {prefix + "*i*", "d/*z*" + suffix, ""},
		{prefix + "*ᅡ*", "d/*ᄀ*" + suffix, prefix + "가" + suffix},
	} {
		a, b := scope(t, tc.left), scope(t, tc.right)
		for _, pair := range [][2]Scope{{a, b}, {b, a}} {
			got, err := WriteScopesOverlap(pair[0], pair[1])
			if err != nil || got != tc.want {
				t.Errorf("overlap %q and %q: got %q, %v, want %q", tc.left, tc.right, got, err, tc.want)
			}
			if got != "" {
				if hit, err := ConflictsPath(got, pair[0]); err != nil || !hit {
					t.Errorf("invalid witness %q: %v", got, err)
				}
			}
		}
	}
	if got, err := WriteScopesOverlap(scope(t, "d/b", "d/a"), scope(t, "d/a", "d/b")); err != nil || got != "d/a" {
		t.Errorf("unstable tie: %q %v", got, err)
	}
}

func TestWitnessBounds(t *testing.T) {
	large := largeScope(t)
	exact := scope(t, strings.Repeat("d/", 1)+strings.Repeat("x", 200))
	for len(exact) < 12 {
		exact = append(exact, exact[0])
	}
	for _, pair := range [][2]Scope{{large, large}, {exact, large}} {
		if _, err := WriteScopesOverlap(pair[0], pair[1]); err == nil || !strings.Contains(err.Error(), "product") {
			t.Errorf("missed product limit: %v", err)
		}
	}
	var table spellingTable
	if got := table.commonLeaf("*", "*", 0); got != "" {
		t.Errorf("zero budget witness %q", got)
	}
	if got := table.shortest("각가A"); got != "각가A" {
		t.Errorf("syllable spelling: %q", got)
	}
	a := scope(t, "a")[0]
	for _, bad := range []string{"b", strings.Repeat("a", 513)} {
		if got := table.validate(bad, [2]ScopeAtom{a, a}); got != "" {
			t.Errorf("accepted impossible witness %q", got)
		}
	}
	for _, p := range []string{"d/" + strings.Repeat("é", 127) + strings.Repeat("?", 128), "d/" + strings.Repeat("ᾂ", 127) + "????"} {
		s := scope(t, p)
		got, err := WriteScopesOverlap(s, scope(t, "d/*"))
		hit, pathErr := AllowsPath(got, s)
		if err != nil || pathErr != nil || !hit {
			t.Errorf("unreachable compressed witness %q: %v, %v", got, err, pathErr)
		}
	}
}
