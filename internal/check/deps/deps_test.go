package deps

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func writeFixture(t *testing.T, root, name, body string) {
	t.Helper()
	path := filepath.Join(root, name)
	if err := os.MkdirAll(filepath.Dir(path), 0755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, []byte(body), 0644); err != nil {
		t.Fatal(err)
	}
}

func wantFailure(t *testing.T, err error, reason string) {
	t.Helper()
	if err == nil || !strings.Contains(err.Error(), reason) {
		t.Fatalf("got %v, want error containing %q", err, reason)
	}
}

func TestCheck(t *testing.T) {
	root := t.TempDir()
	cfg := []byte(`{"deps":{"module":"sample","external":{}}}`)
	const manifest = "module sample\ngo 1.25.0\n"
	env := []string{
		"PATH=" + os.Getenv("PATH"), "HOME=" + t.TempDir(), "TMPDIR=" + t.TempDir(),
		"GOCACHE=" + os.Getenv("GOCACHE"), "GOTOOLCHAIN=local", "GOPROXY=off",
		"GOENV=off", "CGO_ENABLED=0", "GOWORK=off", "GOFLAGS=-mod=readonly -buildvcs=false",
	}
	wantFailure(t, Check(root, []byte("{"), env), "check-policy.json")
	wantFailure(t, Check(root, []byte("{}"), env), "deps.module")
	wantFailure(t, Check(root, cfg, nil), "CGO_ENABLED")
	wantFailure(t, Check(root, cfg, append(env, "CGO_ENABLED=1")), "CGO_ENABLED")
	wantFailure(t, Check(root, cfg, env), "go mod edit")

	writeFixture(t, root, "go.mod", manifest+"replace other.org/lib => ../outside\n")
	wantFailure(t, Check(root, cfg, env), "replace")
	writeFixture(t, root, "go.mod", "module sample\ngo 1.999.0\n")
	wantFailure(t, Check(root, cfg, env), "go list std")

	writeFixture(t, root, "go.mod", manifest)
	writeFixture(t, root, ".git/ignore.go", "invalid")
	writeFixture(t, root, "lib/lib.go", "package lib\nimport _ \"fmt\"\n")
	writeFixture(t, root, "lib/lib_test.go", "package lib_test\nimport _ \"sample/lib\"\n")
	if err := Check(root, cfg, env); err != nil {
		t.Fatal(err)
	}

	writeFixture(t, root, "lib/lib_test.go", "package lib_test\nimport _ \"sample/missing\"\n")
	wantFailure(t, Check(root, cfg, env), "sample/missing")
	writeFixture(t, root, "lib/lib_test.go", "package lib_test\nimport _ \"example.org/test\"\n")
	wantFailure(t, Check(root, cfg, env), "lib_test.go:2:")
}

func samplePolicy() policy {
	return policy{Module: "sample", External: map[string][]string{
		"example.org/one":  {"example.org/one/match"},
		"example.org/tree": {"example.org/tree/..."},
	}}
}

func TestModuleSources(t *testing.T) {
	p := samplePolicy()
	_, err := p.graphArgs([]byte("!"))
	wantFailure(t, err, "go.mod")
	_, err = p.graphArgs([]byte(`{"Module":{"Path":"wrong"}}`))
	wantFailure(t, err, "expected module")
	_, err = p.graphArgs([]byte(`{"Module":{"Path":"sample"},"Require":[{"Path":"other.org/lib","Indirect":true}]}`))
	wantFailure(t, err, "other.org/lib")
	args, err := p.graphArgs([]byte(`{"Module":{"Path":"sample"},"Require":[{"Path":"example.org/one"}],"Tool":[{"Path":"sample/cmd/check"}]}`))
	if err != nil || args[len(args)-1] != "sample/cmd/check" {
		t.Fatalf("tool must enter dependency graph: %q, %v", args, err)
	}
}

func TestImportsRegardlessOfBuildTags(t *testing.T) {
	p := samplePolicy()
	root := t.TempDir()
	wantFailure(t, p.checkImports(filepath.Join(root, "missing"), nil), "missing")
	writeFixture(t, root, ".git", "gitdir: ../metadata")
	const name = "ignored.go"
	writeFixture(t, root, name, "invalid")
	wantFailure(t, p.checkImports(root, nil), name)
	for _, path := range []string{"C", "example.org/one/match/child", "example.org/treelike", "sample/../foreign", "vendor/tool"} {
		writeFixture(t, root, name, "//go:build never\n\npackage sample\nimport _ \""+path+"\"\n")
		wantFailure(t, p.checkImports(root, []byte("vendor/tool\n")), path)
	}
	for _, path := range []string{"sample", "sample/ok", "example.org/one/match", "example.org/tree", "example.org/tree/leaf"} {
		if !p.allowsImport(path, nil) {
			t.Errorf("rejected %q", path)
		}
	}
}

func TestSelectedGraph(t *testing.T) {
	p := samplePolicy()
	// The final entry is a dependency recompiled for an external test.
	const ok = `
	{"ImportPath":"fmt","Standard":true}
	{"ImportPath":"sample/x.test","Module":{"Path":"sample","Main":true}}
	{"ImportPath":"example.org/tree/a [sample/x.test]","Module":{"Path":"example.org/tree"}}
	`
	if err := p.checkGraph([]byte(ok)); err != nil {
		t.Fatal(err)
	}
	wantFailure(t, p.checkGraph(nil), "empty")
	for _, tc := range []struct{ pkg, reason string }{
		{"{", "go list"},
		{`{"ImportPath":"other.org/transitive","Module":{"Path":"other.org/transitive"}}`, "transitive"},
		{`{"ImportPath":"example.org/one/forbidden","Module":{"Path":"example.org/one"}}`, "forbidden"},
		{`{"ImportPath":"example.org/tree/a","Module":{"Path":"example.org/one"}}`, "example.org/tree/a"},
		{`{"ImportPath":"example.org/tree/a","Module":{"Path":"example.org/tree","Replace":{"Path":"../other"}}}`, "replaced"},
		{`{"ImportPath":"unowned"}`, "unowned"},
		{`{"ImportPath":"runtime/cgo","Standard":true,"CgoFiles":["cgo.go"]}`, "CGO"},
	} {
		wantFailure(t, p.checkGraph([]byte(ok+tc.pkg)), tc.reason)
	}
}
