package integration

import (
	"bbx-go/assembly/container"
	"os"
	"path/filepath"
	"testing"
)

func TestHookSessionRootAlias(t *testing.T) {
	home := t.TempDir()
	t.Setenv("HOME", home)
	brain := container.AGYBrainDir()
	dir := filepath.Join(home, "brain-data")
	if err := os.MkdirAll(filepath.Dir(brain), 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(filepath.Join(dir, "session-A"), 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(dir, brain); err != nil {
		t.Fatal(err)
	}
	resolved, err := filepath.EvalSymlinks(filepath.Join(brain, "session-A"))
	if err != nil {
		t.Fatal(err)
	}
	if container.FindAGYSession("session-A") != filepath.Join(brain, "session-A") || container.FindAGYSession(resolved) != resolved || container.FindAGYSession(home+"/session-A") != "" {
		t.Fatal("session ownership mismatch")
	}
}
