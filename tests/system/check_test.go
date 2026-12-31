package system_test

import (
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
)

// Exercise the shipped command and Git's own hook dispatch, never checker internals.
func TestCommitThroughInstalledHooks(t *testing.T) {
	work := t.TempDir()
	repo := filepath.Join(work, "repo")
	check := filepath.Join(work, "bbx-check")
	src := filepath.Join("..", "..")

	// In particular, no index, hook path or Git directory from the outer commit.
	env := []string{
		"PATH=" + os.Getenv("PATH"), "HOME=" + work, "TMPDIR=" + work,
		"GOCACHE=" + os.Getenv("GOCACHE"), "GOMODCACHE=" + os.Getenv("GOMODCACHE"),
		"GOENV=off", "GOTOOLCHAIN=local", "GOWORK=off", "GOPROXY=off",
		"GOFLAGS=-mod=readonly -buildvcs=false", "CGO_ENABLED=0",
		"GIT_CONFIG_NOSYSTEM=1", "GIT_AUTHOR_NAME=BBX", "GIT_COMMITTER_NAME=BBX",
		"GIT_AUTHOR_EMAIL=test@example.invalid", "GIT_COMMITTER_EMAIL=test@example.invalid",
	}
	run := func(dir string, diagnostics []string, name string, args ...string) string {
		t.Helper()
		cmd := exec.CommandContext(t.Context(), name, args...)
		cmd.Dir, cmd.Env = dir, env
		data, err := cmd.CombinedOutput()
		if len(diagnostics) == 0 {
			if err != nil {
				t.Fatalf("%s: %v\n%s", cmd, err, data)
			}
		} else {
			var exit *exec.ExitError
			if !errors.As(err, &exit) || exit.ExitCode() <= 0 {
				t.Fatalf("%s: expected rejection, got %v\n%s", cmd, err, data)
			}
			for _, want := range diagnostics {
				if !strings.Contains(string(data), want) {
					t.Fatalf("%s: missing %q\n%s", cmd, want, data)
				}
			}
		}
		return strings.TrimSpace(string(data))
	}
	git := func(args ...string) string {
		t.Helper()
		return run(repo, nil, "git", args...)
	}
	write := func(name, body string) {
		t.Helper()
		path := filepath.Join(repo, name)
		if err := os.MkdirAll(filepath.Dir(path), 0755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(path, []byte(body), 0644); err != nil {
			t.Fatal(err)
		}
	}

	run(src, nil, "go", "build", "-o", check, "./cmd/bbx-check")
	for _, file := range []string{"go.mod", "check-policy.json", "tests/suites.json", "docs/architecture.md", "docs/migration.md"} {
		data, err := os.ReadFile(filepath.Join(src, file))
		if err != nil {
			t.Fatal(err)
		}
		write(file, string(data))
	}
	const pkg = "internal/check/sample/"
	const impl = pkg + "sample.go"
	const original = "package sample\nfunc Value() int { return 1 }\n"
	write(impl, original)
	write(pkg+"sample_test.go", `package sample
import "testing"
func TestValue(t *testing.T) {
	if Value() != 1 { t.Fatal("wrong value") }
}
`)
	git("init", "-b", "main")
	git("add", ".")
	git("commit", "-m", "test(sample):建立独立样本")
	base := git("rev-parse", "HEAD")
	run(repo, nil, check, "install")
	run(repo, nil, check, "fast")
	if status := git("status", "--porcelain"); status != "" {
		t.Fatalf("installation changed the work tree: %s", status)
	}

	const script = pkg + "legacy.py"
	write(script, "pass\n")
	git("add", script)
	run(repo, []string{"source", script}, "git", "commit", "-m", "test(sample):增加脚本")
	git("rm", "-f", script)

	// A working-tree repair must not rescue the uncovered version in the index.
	const uncovered = original + "func Extra() int { return 2 }\n"
	const repaired = "package sample\nfunc Value() int { return 2 - 1 }\n"
	write(impl, uncovered)
	git("add", impl)
	write(impl, repaired)
	run(repo, nil, check, "unit")
	run(repo, []string{"unit", "sample.go"}, check, "commit")
	run(repo, []string{"unit", "sample.go"}, "git", "commit", "-m", "feat(sample):增加未测函数")

	// In the other direction Git must preserve the unstaged edit, even on success.
	git("add", impl)
	write(impl, uncovered)
	tree := git("write-tree")
	run(repo, nil, check, "commit")
	run(repo, []string{"标题"}, "git", "commit", "-m", "bad title")
	if got := git("rev-parse", "HEAD"); got != base {
		t.Fatalf("rejected commit moved HEAD from %s to %s", base, got)
	}
	git("commit", "-m", "fix(sample):保留已测实现")
	if got := git("rev-parse", "HEAD^", "HEAD^{tree}"); got != base+"\n"+tree {
		t.Fatalf("expected parent %s and staged tree %s, got %s", base, tree, got)
	}
	// Git itself ignores a failed post-commit hook. Check the receipt directly.
	receipt := filepath.Join(repo, ".git", "bbx", "receipts", git("rev-parse", "HEAD"))
	if data, err := os.ReadFile(receipt); err != nil || string(data) != tree+"\n"+base+"\n" {
		t.Fatalf("missing or incorrect receipt: %q, %v", data, err)
	}
	if _, err := os.Stat(filepath.Join(repo, ".git", "bbx", "pending")); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("expected pending receipt to be removed, got %v", err)
	}
	if data, err := os.ReadFile(filepath.Join(repo, impl)); err != nil || string(data) != uncovered {
		t.Fatalf("unstaged change lost: %q, %v", data, err)
	}
	git("restore", "--worktree", "--", impl)
	if status := git("status", "--porcelain", "--ignored"); status != "" {
		t.Fatalf("unexpected residual files: %s", status)
	}
}
