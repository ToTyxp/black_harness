package integration

import (
	"bytes"
	"os"
	"os/exec"
	"path/filepath"
	"testing"
)

func TestCLIProcessClosedReader(t *testing.T) {
	root := t.TempDir()
	binary := filepath.Join(root, "bbx")
	build := exec.Command("go", "build", "-o", binary, "./assembly/cmd/bbx")
	build.Dir = "../.."
	build.Env = []string{"CGO_ENABLED=0", "GOENV=off", "GOWORK=off", "GOPROXY=off", "GOTOOLCHAIN=local", "GOFLAGS=-mod=readonly -buildvcs=false", "PATH=" + os.Getenv("PATH"), "HOME=" + root, "TMPDIR=" + root, "GOCACHE=" + os.Getenv("GOCACHE")}
	if data, err := build.CombinedOutput(); err != nil {
		t.Fatalf("%v: %s", err, data)
	}
	reader, writer, err := os.Pipe()
	if err != nil {
		t.Fatal(err)
	}
	if err := reader.Close(); err != nil {
		t.Fatal(err)
	}
	defer writer.Close()
	cmd := exec.Command(binary, "bad-command")
	cmd.Dir = root
	cmd.Env = []string{"PATH=" + root, "HOME=" + root, "TMPDIR=" + root, "BBX_LOG_DIR=" + filepath.Join(root, "logs")}
	var diag bytes.Buffer
	cmd.Stdout = writer
	cmd.Stderr = &diag
	if err := cmd.Run(); err == nil || cmd.ProcessState == nil || cmd.ProcessState.ExitCode() != 141 || diag.Len() != 0 {
		t.Fatal(err, diag.String())
	}
}
