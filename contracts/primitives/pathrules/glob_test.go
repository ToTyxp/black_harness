package pathrules

import "testing"

func TestProtection(t *testing.T) {
	for _, name := range []string{"é", "e\u0301", "ß"} {
		path := "tests/test_" + name + ".py"
		if !Matches(path, "tests/test_??.py", false) || Matches(path, "tests/test_?.py", false) || !Matches(path, "tests/test_?.py", true) || !Matches(path, "tests/test_[éß].py", true) || Matches(path, "tests/test_?[s\u0301].py", true) || !Matches("tests/"+name+name, "tests/???", true) {
			t.Errorf("folded unit mismatch: %q", name)
		}
	}
	patterns := []string{"**/[éß].py", "docs/**/file[0-9].[!x]", "private/", "x/[]a]", "dir/[abc?", EscapeProtectBrackets("pages/[id].*"), "other/[!a-z]"}
	for p, want := range map[string]bool{"É.py": true, "x/e\u0301.py": true, "x/y/ß.py": true, "docs/file3.Y": true, "private": true, "private/sub": true, "e.py": false, "s.py": false, "docs/file3.x": false, "docs/filea.Y": false, "x/]": true, "dir/[abca": true, "pages/[id].ts": true, "pages/i.ts": false, "other/Z": false, "x/unnamed": false} {
		if got, err := MatchesPathGlobs(p, patterns); err != nil || got != want {
			t.Errorf("protect %q: %v, %v, expected %v", p, got, err, want)
		}
	}
	if _, err := MatchesPathGlobs("/x", patterns); err == nil {
		t.Fatal("accepted invalid path")
	}
	if _, err := MatchesPathGlobs("x", []string{"x", "../bad"}); err == nil {
		t.Fatal("ignored invalid second glob")
	}
}
