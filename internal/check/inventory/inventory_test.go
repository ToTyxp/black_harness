package inventory

import (
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
)

func fixture(t *testing.T, files map[string]string) string {
	t.Helper()
	root := t.TempDir()
	files["go.mod"] = "module bbx-go\n\ngo 1.25.0\n"
	for name, text := range files {
		file := filepath.Join(root, name)
		if err := os.MkdirAll(filepath.Dir(file), 0700); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(file, []byte(text), 0600); err != nil {
			t.Fatal(err)
		}
	}
	return root
}

func goEnv() []string {
	env := []string{"GOTOOLCHAIN=local", "GOENV=off", "GOWORK=off", "GOPROXY=off", "CGO_ENABLED=0"}
	for _, key := range []string{"PATH", "HOME", "TMPDIR", "GOCACHE", "GOMODCACHE"} {
		env = append(env, key+"="+os.Getenv(key))
	}
	return env
}

func TestNativeInventory(t *testing.T) {
	root := fixture(t, map[string]string{
		".git/run/cache.go":              "invalid source",
		"main.go":                        "package main\nfunc main() {}",
		"p/f.go":                         "package p\nimport _ \"strconv\"\nfunc F() int { return 42 }",
		"p/g.go":                         "package p\nvar G = func() { F() }",
		"p/api.go":                       "package p\ntype API interface { F() int }",
		"p/f_test.go":                    "package p\nimport _ \"fmt\"\nfunc helper() {}",
		"p/external_test.go":             "package p_test\nimport _ \"bbx-go/p\"\nimport _ \"fmt\"",
		"tests/integration/apis_test.go": "package integration",
		"tests/system/cli_test.go":       "package system_test",
		"values/const.go":                "package values\nconst Answer = 42",
	})
	got, err := List(root, goEnv())
	want := []Package{
		{Path: "bbx-go", Files: []string{"bbx-go/main.go"}},
		{
			Path:         "bbx-go/p",
			Files:        []string{"bbx-go/p/f.go", "bbx-go/p/g.go"},
			Declarations: []string{"bbx-go/p/api.go"},
			Tests:        []string{"bbx-go/p/f_test.go", "bbx-go/p/external_test.go"},
			Imports:      []string{"bbx-go/p", "fmt", "strconv"},
		},
		{Path: "bbx-go/values", Declarations: []string{"bbx-go/values/const.go"}},
	}
	if err != nil || !reflect.DeepEqual(got, want) {
		t.Fatalf("List = %#v, %v, want %#v", got, err, want)
	}
}

func TestOmissions(t *testing.T) {
	root := fixture(t, map[string]string{
		"p.go":               "package p",
		".hidden/missing.go": "package hidden",
		"testdata/main.go":   "package main",
		"_removed/f.go":      "package removed",
		"tagged.go":          "//go:build neverincluded\n\npackage p",
		"tagged_test.go":     "//go:build neverincluded\n\npackage p",
		"other/a_windows.go": "//go:build !windows\n\npackage other",
	})
	got, err := List(root, goEnv())
	want := ".hidden/missing.go, _removed/f.go, other/a_windows.go, tagged.go, tagged_test.go, testdata/main.go"
	if got != nil || err == nil || !strings.Contains(err.Error(), want) {
		t.Fatalf("expected all omissions, got %v, %v", got, err)
	}
}

func TestInvalidTrees(t *testing.T) {
	for _, tc := range []struct {
		name  string
		files map[string]string
		want  string
	}{
		{"nested", map[string]string{"nested/go.mod": "module nested"}, "nested module"},
		{"syntax", map[string]string{"bad.go": "invalid"}, "bad.go"},
		{"entry", map[string]string{"main_test.go": "package main\nfunc main(){}"}, "main entry"},
		{"init", map[string]string{"lib_test.go": "package lib\nfunc init(){}"}, "init entry"},
		{"package", map[string]string{"a.go": "package a", "b.go": "package b"}, "go list"},
		{"test only", map[string]string{"lib/lib_test.go": "package lib"}, "lib:"},
		{"mixed suite", map[string]string{"tests/system/bad.go": "package system"}, "tests/system:"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			got, err := List(fixture(t, tc.files), goEnv())
			if got != nil || err == nil || !strings.Contains(err.Error(), tc.want) {
				t.Fatalf("wanted %q, got %v, %v", tc.want, got, err)
			}
		})
	}
}

func TestSources(t *testing.T) {
	root := fixture(t, map[string]string{"README.md": "docs"})
	if got, err := List(root, goEnv()); err != nil || len(got) != 0 {
		t.Fatalf("expected no Go files, got %v, %v", got, err)
	}
	if _, err := List(filepath.Join(root, "absent"), goEnv()); !os.IsNotExist(err) {
		t.Fatalf("missing root: %v", err)
	}
	if err := os.Symlink("README.md", filepath.Join(root, "x.go")); err != nil {
		t.Fatal(err)
	}
	if _, err := List(root, goEnv()); err == nil || !strings.Contains(err.Error(), "x.go") {
		t.Fatalf("unexpected symlink result: %v", err)
	}
}

func TestToolUnavailable(t *testing.T) {
	root := fixture(t, map[string]string{"p.go": "package p"})
	t.Setenv("PATH", root)
	if _, err := List(root, goEnv()); err == nil || !strings.Contains(err.Error(), "go list") {
		t.Fatalf("unexpected missing tool result: %v", err)
	}
}

func TestRejectBadGoList(t *testing.T) {
	for _, output := range []string{
		"{",
		`{"Dir":"relative"}`,
		`{"Dir":"/root","ImportPath":"p","GoFiles":["p.go","p.go"]}`,
		`{"Dir":"/root","ImportPath":"p","GoFiles":["x.go"]}`,
		`{"Dir":"/root","ImportPath":"p","GoFiles":["p.go"]}]`,
		"",
	} {
		if got, err := match("/root", map[string]kind{"p.go": implementation}, []byte(output)); err == nil || got != nil {
			t.Errorf("accepted inconsistent listing %q: %v", output, got)
		}
	}
}
