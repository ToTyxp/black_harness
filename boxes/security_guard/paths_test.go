package securityguard

import (
	"encoding/json"
	"os"
	"path/filepath"
	"slices"
	"testing"
)

func TestGuardPathsContract(t *testing.T) {
	data, err := os.ReadFile("../../tests/fixtures/guard_paths.json")
	if err != nil {
		t.Fatal(err)
	}
	var f struct {
		Cases []struct {
			Raw, Absolute               string
			Patterns, Normalized, Forms []string
			Within                      bool
		}
	}
	if err = json.Unmarshal(data, &f); err != nil {
		t.Fatal(err)
	}
	for i, tc := range f.Cases {
		if got, err := Absolute(tc.Raw, "/repo", "/home/a"); err != nil || got != tc.Absolute {
			t.Fatalf("absolute %q, %v", got, err)
		}
		if got, err := NormalizeProtectedGlobs(tc.Patterns); err != nil || !slices.Equal(got, tc.Normalized) {
			t.Fatalf("normalized %v, %v", got, err)
		}
		path := []string{"/repo/p/../x", "/repo/x"}[i]
		if got, err := PathForms(path); err != nil || !slices.Equal(got, tc.Forms) {
			t.Fatalf("forms %v, %v", got, err)
		}
		if got := Within([]string{"/repo/p", "/repository/p"}[i], "/repo/"); got != tc.Within {
			t.Fatalf("within %d: %v", i, got)
		}
	}
}
func TestPathEdges(t *testing.T) {
	if got, err := Absolute("f", "/r/", "/h"); err != nil || got != "/r/f" {
		t.Fatal(got, err)
	}
	if got, err := Absolute("f", "", "/h"); err != nil || got != "f" {
		t.Fatal(got, err)
	}
	if got, err := Absolute("x\x00y", "/r", "/h"); err == nil || err.Error() != "NUL in path" || got != "" {
		t.Fatal(got, err)
	}
	if got, err := NormalizeProtectedGlobs([]string{"../up"}); err == nil || got != nil {
		t.Fatal(got, err)
	}
	if !Within("/r", "/r") || !Within("/r", "/") || Within("/root", "/r") {
		t.Fatal("path prefix boundary")
	}
	root := t.TempDir()
	link := filepath.Join(root, "l")
	if err := os.Symlink("target", link); err != nil {
		t.Fatal(err)
	}
	want := []string{link, filepath.Join(root, "target")}
	if got, err := PathForms(link); err != nil || !slices.Equal(got, want) {
		t.Fatalf("dangling link %v, %v, want %v", got, err, want)
	}
}
func TestPathFormsNUL(t *testing.T) {
	if forms, err := PathForms("a\x00b"); err == nil || err.Error() != "lstat: embedded null character in path" || forms != nil {
		t.Fatalf("NUL in path: %v %v", forms, err)
	}
}
