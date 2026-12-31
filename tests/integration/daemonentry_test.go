package integration

import (
	"bytes"
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
)

func TestDaemonEntryProcess(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "bbx-pool-daemon")
	cmd := exec.CommandContext(t.Context(), "go", "build", "-o", path, "./assembly/cmd/bbx-pool-daemon")
	cmd.Dir = "../.."
	cmd.Env = []string{"CGO_ENABLED=0", "GOTOOLCHAIN=local", "GOWORK=off", "GOENV=off", "GOPROXY=off", "GOFLAGS=-mod=readonly -buildvcs=false"}
	for _, k := range []string{"HOME", "PATH", "TMPDIR", "GOCACHE", "GOMODCACHE", "GOPATH"} {
		cmd.Env = append(cmd.Env, k+"="+os.Getenv(k))
	}
	if out, err := cmd.CombinedOutput(); err != nil {
		t.Fatal(err, string(out))
	}
	lock, err := os.CreateTemp(dir, "pool-lock")
	if err != nil {
		t.Fatal(err)
	}
	defer lock.Close()
	child := exec.CommandContext(t.Context(), path, dir, "unused", "snapshot", "3")
	child.Dir = dir
	child.Env = []string{"HOME=" + dir, "TMPDIR=" + dir}
	child.ExtraFiles = []*os.File{lock}
	child.Stdin = strings.NewReader("{}\n")
	var diagnostics bytes.Buffer
	child.Stderr = &diagnostics
	var exit *exec.ExitError
	if out, err := child.Output(); !errors.As(err, &exit) || exit.ExitCode() != 1 || len(out) > 0 || diagnostics.String() != "Invalid pool bootstrap payload\n" {
		t.Fatalf("status %v, stdout %q stderr %q", err, out, diagnostics.String())
	}
}
