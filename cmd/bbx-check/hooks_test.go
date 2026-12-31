package main

import (
	"errors"
	"io"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestHookDispatch(t *testing.T) {
	w := repository(t)
	gitTest(t, w, "commit", "-qm", "chore(sample):初始提交")
	if err := w.dispatch([]string{".git/hooks/pre-commit"}); err != nil {
		t.Fatal(err)
	}
	msg := filepath.Join(w.home, "message")
	if err := os.WriteFile(msg, []byte("bad"), 0600); err != nil {
		t.Fatal(err)
	}
	if err := w.dispatch([]string{"commit-msg", msg}); err == nil || !strings.Contains(err.Error(), "标题") {
		t.Fatal(err)
	}
	if w.dispatch([]string{"commit-msg"}) == nil {
		t.Fatal("missing message")
	}
	gitTest(t, w, "commit", "--allow-empty", "-qm", "chore(sample):验证回执")
	if err := w.dispatch([]string{"post-commit"}); err != nil {
		t.Fatal(err)
	}
	if err := w.install("", io.ErrUnexpectedEOF); !errors.Is(err, io.ErrUnexpectedEOF) {
		t.Fatal(err)
	}
	t.Setenv("GIT_CONFIG_GLOBAL", os.DevNull)
	if err := w.command([]string{"install"}); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Lstat(filepath.Join(w.root, ".git/hooks/pre-commit")); err != nil {
		t.Fatal(err)
	}
}
