package main

import (
	"bytes"
	"io"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func write(t *testing.T, root, name, text string) {
	t.Helper()
	path := filepath.Join(root, name)
	if err := os.MkdirAll(filepath.Dir(path), 0755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, []byte(text), 0644); err != nil {
		t.Fatal(err)
	}
}

func fixture(t *testing.T) string {
	t.Helper()
	root := t.TempDir()
	if err := os.Mkdir(filepath.Join(root, ".git"), 0700); err != nil {
		t.Fatal(err)
	}
	for _, name := range []string{"go.mod", policyFile, "docs/migration.md", "docs/architecture.md", "tests/suites.json"} {
		b, err := os.ReadFile(filepath.Join("../..", name))
		if err != nil {
			t.Fatal(err)
		}
		write(t, root, name, string(b))
	}
	write(t, root, "internal/check/sample/a.go", "package sample\nfunc Value()int{return 1}\n")
	write(t, root, "internal/check/sample/a_test.go", "package sample\nimport \"testing\"\nfunc TestOne(t *testing.T){if Value()!=1{t.Fatal(Value())}}")
	return root
}

func invoke(root string, out io.Writer, args ...string) error {
	return run(root, append([]string{"bbx-check"}, args...), out)
}

func TestFast(t *testing.T) {
	root := fixture(t)
	var out bytes.Buffer
	if err := invoke(root, &out, "fast"); err != nil || !strings.Contains(out.String(), "fast OK") {
		t.Fatal(err, out.String())
	}
	if err := invoke(root, &out, "release-check"); err == nil || !strings.Contains(err.Error(), "catalog") {
		t.Fatalf("release entries missing: %v", err)
	}
	w, _ := open(root, &out)
	b, _ := os.ReadFile(filepath.Join(root, policyFile))
	if err := w.static(root, b, nil); err != nil {
		t.Fatal(err)
	}
	for _, test := range []struct{ file, content, want string }{
		{"tests/suites.json", "{}", "catalog"}, {"check-policy.json", "{", "source"}, {"x.py", "print(1)", "source"},
		{"boxes/a/a.go", "package a\nimport _ \"bbx-go/internal/check/sample\"", "architecture"},
		{"go.mod", "module wrong\n", "deps"},
	} {
		dir := fixture(t)
		write(t, dir, test.file, test.content)
		if err := invoke(dir, io.Discard, "fast"); err == nil || !strings.Contains(err.Error(), test.want) {
			t.Errorf("%s: %v", test.file, err)
		}
	}
	for _, args := range [][]string{{}, {"bad"}, {"fast", "extra"}, {"fast"}} {
		dir := fixture(t)
		if err := os.Remove(filepath.Join(dir, policyFile)); err != nil {
			t.Fatal(err)
		}
		if err := invoke(dir, io.Discard, args...); err == nil {
			t.Fatal(args)
		}
	}
	broken := t.TempDir()
	if err := invoke(broken, io.Discard, "fast"); err == nil {
		t.Fatal("not a checkout")
	}
	if _, err := os.Stat(filepath.Join(broken, ".git")); !os.IsNotExist(err) {
		t.Fatal(err)
	}
	linked := fixture(t)
	target := t.TempDir()
	if err := os.Symlink(target, filepath.Join(linked, ".git/bbx")); err != nil {
		t.Fatal(err)
	}
	if err := invoke(linked, io.Discard, "fast"); err == nil {
		t.Fatal("linked evidence directory")
	}
	if names, err := os.ReadDir(target); err != nil || len(names) != 0 {
		t.Fatal(names, err)
	}
	write(t, broken, ".git", "x")
	if err := invoke(broken, io.Discard, "fast"); err == nil {
		t.Fatal("invalid work directory")
	}
}

func TestProcess(t *testing.T) {
	root := fixture(t)
	old := os.Args
	defer func() { os.Args = old }()
	os.Args = []string{"bbx-check", "fast"}
	t.Chdir(root)
	main()
	code := 0
	launch([]string{"bbx-check", "unknown"}, func(c int) { code = c })
	if code != 1 {
		t.Fatal(code)
	}
}
