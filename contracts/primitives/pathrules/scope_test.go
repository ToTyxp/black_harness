package pathrules

import (
	"fmt"
	"strings"
	"testing"
)

func scope(t *testing.T, patterns ...string) Scope {
	t.Helper()
	s, err := CompileScope(patterns, true)
	if err != nil {
		t.Fatal(err)
	}
	return s
}

func TestWriteLanguage(t *testing.T) {
	s := scope(t, "a/src/", "*.md", "tests/test_*occ*.py", "d/??", "pages/[id].*")
	for p, want := range map[string]bool{
		"a/src/x": true, "a/src/b/c": true, "*.md": true, "tests/test_occ.py": true, "tests/test_ui_occ2.py": true, "d/ß": true,
		"a/src": false, "README.md": false, "tests/x/test_occ.py": false, "d/a": false, "pages/[id].ts": true, "pages/i.ts": false,
	} {
		if got, err := AllowsPath(p, s); err != nil || got != want {
			t.Errorf("%s: got %v %v, want %v", p, got, err, want)
		}
	}
	for _, bad := range []string{"**/*.py", "a/*/x", "d/a?*", "a/../b", "d/[é]", "pages/[id].*"} {
		if _, err := CompileScope([]string{bad}, false); err == nil {
			t.Errorf("accepted %q", bad)
		}
	}
	if _, err := AllowsPath("/x", s); err == nil {
		t.Fatal("accepted invalid path")
	}
	if _, err := ConflictsPath("a/..", s); err == nil {
		t.Fatal("accepted invalid reserved path")
	}
	s = scope(t, "src/long/sub", "src/b")
	for p, want := range map[string]bool{"src": true, "src/long": true, "src/b/deeper": true, "src/long/other": false, "src/b": true, "x": false} {
		if got, err := ConflictsPath(p, s); err != nil || got != want {
			t.Errorf("conflict %s: %v %v, expected %v", p, got, err, want)
		}
	}
}

func largeScope(t *testing.T) Scope {
	t.Helper()
	var patterns []string
	for i := 0; i < 12; i++ {
		patterns = append(patterns, fmt.Sprintf("d/%d*%s", i, strings.Repeat("a", 200)))
	}
	return scope(t, patterns...)
}

func TestScopeRelations(t *testing.T) {
	outer := scope(t, "d/*a*", "d/??", "src/**")
	inner := scope(t, "d/a*.py", "d/b?", "src/sub/**")
	for _, tc := range []struct {
		outer, inner     Scope
		contains, shrink bool
	}{
		{outer, inner, true, true}, {outer, outer, true, false}, {outer, nil, true, false},
		{scope(t, "d/?", "d/??"), scope(t, "d/*"), false, false},
		{scope(t, "d/*"), scope(t, "d/**"), false, false},
		{scope(t, "src/**"), scope(t, "src"), false, false},
		{scope(t, "**"), outer, true, true},
		{scope(t, "app/[locale]/**"), scope(t, "app/[locale]/page.tsx"), true, true},
	} {
		if got, err := ScopeContains(tc.outer, tc.inner); got != tc.contains || err != nil {
			t.Errorf("%v contains %v: %v, %v", tc.outer, tc.inner, got, err)
		}
		if got, err := StrictShrink(tc.inner, tc.outer); got != tc.shrink || err != nil {
			t.Errorf("%v shrinks %v: %v, %v", tc.inner, tc.outer, got, err)
		}
	}
	large := largeScope(t)
	if _, err := StrictShrink(large, large); err == nil || !strings.Contains(err.Error(), "product") {
		t.Errorf("missing product error: %v", err)
	}
}
