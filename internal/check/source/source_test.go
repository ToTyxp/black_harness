package source

import (
	"encoding/json"
	"errors"
	"io/fs"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func projectPolicy(t *testing.T) []byte {
	t.Helper()
	policy, err := os.ReadFile("../../../check-policy.json")
	if err != nil {
		t.Fatal(err)
	}
	return policy
}

func write(t *testing.T, root, name, text string) {
	t.Helper()
	file := filepath.Join(root, name)
	if err := os.MkdirAll(filepath.Dir(file), 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(file, []byte(text), 0600); err != nil {
		t.Fatal(err)
	}
}

func TestAllowed(t *testing.T) {
	root := t.TempDir()
	policy := projectPolicy(t)
	var cfg struct{ Source rules }
	if err := json.Unmarshal(policy, &cfg); err != nil {
		t.Fatal(err)
	}
	for name, text := range map[string]string{
		".git/hooks/pre-commit":     "\x00",
		".codex/config.toml":        "[agents]\nmax_concurrent_threads_per_session = 4\n",
		"docs/notes.md":             strings.Repeat("x", int(cfg.Source.MaxBytes)),
		"docs/review.md":            "# Report\n\n```text\n#!/bin/sh\n```",
		"check-policy.json":         string(policy),
		"tests/fixtures/cases.json": "[1, 2]",
		"tests/suites.json":         "{}",
		"go.mod":                    "module example\n",
		"internal/check/probe/probe.go": `package probe
import p "os/exec"
func run(tool string) {
    p.Command("go", "test")
    p.CommandContext(nil, "/usr/bin/git", "status")
    p.Command(tool).Run()
    _ = p.Cmd{Path: "go", Args: []string{"go", "version"}}
    func(){}()
}`,
		"tests/system/probe_test.go": `package probe
import "os/exec"
func probe(){ exec.Command("bbx-check", "fast") }
const script = "#!/bin/sh"`,
	} {
		write(t, root, name, text)
	}
	if err := Check(root, policy); err != nil {
		t.Fatal(err)
	}
}

func TestReject(t *testing.T) {
	policy := projectPolicy(t)
	var cfg struct{ Source rules }
	if err := json.Unmarshal(policy, &cfg); err != nil {
		t.Fatal(err)
	}
	const goFile = "cmd/probe/main.go"
	for _, tt := range []struct{ name, text, reason string }{
		{"scripts/check.py", "pass", "forbidden"},
		{"tests/sample.sh", "exit 0", "forbidden"},
		{"cmd/app.js", "console.log()", "forbidden"},
		{"tools/run", "echo ok", "forbidden"},
		{"cmdx/main.go", "package main", "forbidden"},
		{"cmd/x/go.mod", "module other", "forbidden"},
		{"go.work", "go 1.25.0", "forbidden"},
		{"docs/raw.md", "\x00", "binary"},
		{"docs/raw.md", "\xff", "binary"},
		{"docs/run.md", "\uFEFF  #!/usr/bin/env python3\npass", "script"},
		{"docs/large.md", strings.Repeat("x", int(cfg.Source.MaxBytes)+1), "exceeds limit"},
		{"tests/suites.json", "run()", "invalid JSON"},
		{".codex/config.toml", "[hooks]\nrun='sh'", "agents setting"},
		{goFile, "print(42)", "expected"},
		{goFile, "//go:build ignore\n\npackage p\nimport `C`", "cgo"},
		{goFile, "package p\n//go:generate shellWrapper", "generator"},
		{goFile, "package p\nconst s = `\n//go:generate\tpython3\n`", "generator"},
		{goFile, `package p; const payload = "#!/bin/bash\necho hi"`, "embedded script"},
		{goFile, `package p; import "os/exec"; var c = exec.Command("python"+"3","-c","pass")`, "python3"},
		{goFile, `package p; import "os/exec"; const shell = "/bin/zsh"; var c = exec.Command(shell,"-c","true")`, "zsh"},
		{goFile, `package p; import e "os/exec"; var c = e.CommandContext(nil,"/bin/sh","-c","true")`, "/bin/sh"},
		{goFile, `package p; import . "os/exec"; var c = Command("node","-e","0")`, "node"},
		{goFile, `package p; import "os"; func x() { os.StartProcess("perl",nil,nil) }`, "perl"},
		{goFile, `package p; import "syscall"; func x() { syscall.Exec("ruby",nil,nil) }`, "ruby"},
		{goFile, `package p; import "syscall"; const tool="bash"; func x() { syscall.StartProcess(tool,nil,nil) }`, "bash"},
		{goFile, `package p; import e "os/exec"; const shell="/bin/"+"sh"; var run = &e.Cmd{Path:shell}`, "/bin/sh"},
		{"cmd/probe/main_test.go", `package p; import "os/exec"; var c = exec.Command("bash")`, "bash"},
	} {
		t.Run(tt.name, func(t *testing.T) {
			root := t.TempDir()
			write(t, root, tt.name, tt.text)
			if err := Check(root, policy); err == nil || !strings.Contains(err.Error(), tt.name) || !strings.Contains(err.Error(), tt.reason) {
				t.Fatalf("want %s with %q, got %v", tt.name, tt.reason, err)
			}
		})
	}
}

func TestFileMode(t *testing.T) {
	root := t.TempDir()
	policy := projectPolicy(t)
	write(t, root, "docs/sample.md", "text")
	if err := os.Chmod(filepath.Join(root, "docs/sample.md"), 0700); err != nil {
		t.Fatal(err)
	}
	if err := Check(root, policy); err == nil || !strings.Contains(err.Error(), "executable") {
		t.Fatalf("mode: %v", err)
	}
	if err := os.Symlink("sample.md", filepath.Join(root, "docs/link.md")); err != nil {
		t.Fatal(err)
	}
	if err := Check(root, policy); err == nil || !strings.Contains(err.Error(), "docs/link.md") {
		t.Fatalf("link: %v", err)
	}
}

type unreadable struct{ fs.FS }

func (unreadable) ReadFile(string) ([]byte, error) { return nil, fs.ErrPermission }

func TestFailures(t *testing.T) {
	root := t.TempDir()
	for _, policy := range []string{"{", "{}"} {
		if err := Check(root, []byte(policy)); err == nil || !strings.Contains(err.Error(), "check-policy.json") {
			t.Fatalf("policy: %v", err)
		}
	}
	if err := Check(filepath.Join(root, "gone"), projectPolicy(t)); !errors.Is(err, fs.ErrNotExist) {
		t.Fatalf("absent root: %v", err)
	}
	r := rules{MaxBytes: 16}
	tree := os.DirFS(root)
	if err := r.checkFile(tree, "gone"); !errors.Is(err, fs.ErrNotExist) {
		t.Fatalf("stat: %v", err)
	}
	write(t, root, "x", "x")
	if err := r.checkFile(unreadable{tree}, "x"); !errors.Is(err, fs.ErrPermission) {
		t.Fatalf("read: %v", err)
	}
}
