package main

import (
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
)

func gitTest(t *testing.T, w workspace, args ...string) string {
	t.Helper()
	cmd := exec.Command("git", args...)
	cmd.Dir = w.root
	cmd.Env = w.env
	b, err := cmd.CombinedOutput()
	if err != nil {
		t.Fatalf("git %v: %v %s", args, err, b)
	}
	return strings.TrimSpace(string(b))
}

func repository(t *testing.T) workspace {
	t.Helper()
	w, _ := testWorkspace(t)
	gitTest(t, w, "init", "-q", "-b", "main")
	gitTest(t, w, "config", "user.name", "BBX")
	gitTest(t, w, "config", "user.email", "test@example.test")
	gitTest(t, w, "add", "--all")
	return w
}

func TestCommit(t *testing.T) {
	w := repository(t)
	if err := w.command([]string{"commit"}); err != nil {
		t.Fatal(err)
	}
	gitTest(t, w, "commit", "-qm", "test(sample):提交样本")
	if err := w.command([]string{"commit", "HEAD"}); err != nil {
		t.Fatal(err)
	}
	if err := w.command([]string{"commit"}); err != nil {
		t.Fatal(err)
	}
	t.Setenv("GIT_INDEX_FILE", filepath.Join(w.root, ".git", "index"))
	write(t, w.root, "bad.py", "print(1)")
	gitTest(t, w, "add", "bad.py")
	if err := os.Remove(filepath.Join(w.root, "bad.py")); err != nil {
		t.Fatal(err)
	}
	if err := w.commit(""); err == nil || !strings.Contains(err.Error(), "bad.py") {
		t.Fatal(err)
	}
	gitTest(t, w, "add", "--all")
	write(t, w.root, policyFile, "{}")
	gitTest(t, w, "add", policyFile)
	if err := w.commit(""); err == nil || !strings.Contains(err.Error(), "策略") {
		t.Fatal(err)
	}
	gitTest(t, w, "rm", "-f", policyFile)
	if err := w.commit(""); !errors.Is(err, os.ErrNotExist) {
		t.Fatal(err)
	}
	if w.unchanged("absent", nil) == nil {
		t.Fatal("missing parent")
	}
	if w.delta(w.root, "invalid", "missing") == nil {
		t.Fatal("invalid change set")
	}
	write(t, w.root, "sub/go.mod", "module sub")
	if err := w.delta(w.root, "", ""); err == nil || !strings.Contains(err.Error(), "go.mod") {
		t.Fatal(err)
	}
}
