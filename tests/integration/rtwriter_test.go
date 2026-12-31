package integration

import (
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"syscall"
	"testing"

	"bbx-go/assembly/container"
	"bbx-go/assembly/defaults"
)

func TestOCCWriterSnapshotHandoff(t *testing.T) {
	root := t.TempDir()
	git := func(args ...string) string {
		t.Helper()
		cmd := exec.Command("git", args...)
		cmd.Dir = root
		cmd.Env = []string{"HOME=" + root, "TMPDIR=" + root, "PATH=" + os.Getenv("PATH"), "GIT_CONFIG_NOSYSTEM=1"}
		out, err := cmd.CombinedOutput()
		if err != nil {
			t.Fatalf("git %v: %v %s", args, err, out)
		}
		return strings.TrimSpace(string(out))
	}
	git("init", "-q", "-b", "main")
	releases := filepath.Join(root, "releases")
	newSnapshot := func(message string) string {
		t.Helper()
		git("-c", "user.name=Writer", "-c", "user.email=writer@example.test", "commit", "--allow-empty", "-qm", message)
		oid := git("rev-parse", "HEAD")
		if err := os.MkdirAll(filepath.Join(releases, oid, "bbx-runtime"), 0700); err != nil {
			t.Fatal(err)
		}
		return oid
	}
	first := newSnapshot("first")
	second := newSnapshot("second")
	current := filepath.Join(releases, "current")
	if err := os.Symlink(first, current); err != nil {
		t.Fatal(err)
	}
	cfg := filepath.Join(root, "config")
	snapshot := filepath.Join(releases, first, "bbx-runtime")
	parent, err := container.OpenOCCWriter(cfg, snapshot)
	if err != nil {
		t.Fatal(err)
	}
	defer parent.Close()
	other, err := container.OpenOCCWriter(cfg, snapshot)
	if err != nil {
		t.Fatal(err)
	}
	defer other.Close()
	swap, err := os.OpenFile(filepath.Join(cfg, defaults.OCCWritersLock), os.O_RDWR, 0)
	if err != nil {
		t.Fatal(err)
	}
	defer swap.Close()
	exclusive := func() error { return syscall.Flock(int(swap.Fd()), syscall.LOCK_EX|syscall.LOCK_NB) }
	if err := exclusive(); !errors.Is(err, syscall.EWOULDBLOCK) {
		t.Fatalf("writers did not block publish: %v", err)
	}
	// A duplicated open-file description models the descriptor inherited by the detached host.
	duplicate, err := syscall.Dup(int(parent.Fd()))
	if err != nil {
		t.Fatal(err)
	}
	child := os.NewFile(uintptr(duplicate), "held by child")
	defer child.Close()
	parent.Close()
	other.Close()
	if err := exclusive(); !errors.Is(err, syscall.EWOULDBLOCK) {
		t.Fatalf("child lost the lock: %v", err)
	}
	child.Close()
	if err := exclusive(); err != nil {
		t.Fatalf("lock not released: %v", err)
	}
	if err := os.Symlink(second, current+".new"); err != nil {
		t.Fatal(err)
	}
	if err := os.Rename(current+".new", current); err != nil {
		t.Fatal(err)
	}
	swap.Close()
	if stale, err := container.OpenOCCWriter(cfg, snapshot); stale != nil || err == nil {
		t.Fatalf("old snapshot accepted: %v", err)
	}
	next, err := container.OpenOCCWriter(cfg, filepath.Join(releases, second, "bbx-runtime"))
	if err != nil {
		t.Fatal(err)
	}
	next.Close()
}
