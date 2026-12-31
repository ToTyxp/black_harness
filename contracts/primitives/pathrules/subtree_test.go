package pathrules

import "testing"

func TestLiteralSubtree(t *testing.T) {
	if _, err := Subtree("../outside"); err == nil {
		t.Fatal("accepted invalid directory")
	}
	dir, err := Subtree("dir/?")
	if err != nil {
		t.Fatal(err)
	}
	if ok, err := ScopeContains(scope(t, "dir/**"), dir); err != nil || !ok {
		t.Fatalf("ancestor containment: %v %v", ok, err)
	}
	if ok, err := AllowsPath("dir/x/file", dir); err != nil || ok {
		t.Fatalf("literal '?' interpreted as wildcard: %v %v", ok, err)
	}
}
