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

func TestJobHostBinaryWithoutAuthority(t *testing.T) {
	root := t.TempDir()
	exe := filepath.Join(root, "bbx-job-host")
	env := []string{"PATH=" + os.Getenv("PATH"), "HOME=" + root, "TMPDIR=" + root}
	build := exec.Command("go", "build", "-o", exe, "./assembly/cmd/bbx-job-host")
	build.Dir = "../.."
	build.Env = append(env, "GOCACHE="+os.Getenv("GOCACHE"), "GOENV=off", "GOFLAGS=-mod=readonly -buildvcs=false", "GOWORK=off", "GOTOOLCHAIN=local", "GOPROXY=off", "CGO_ENABLED=0")
	if output, err := build.CombinedOutput(); err != nil {
		t.Fatalf("build %v %s", err, output)
	}
	for _, c := range []struct {
		repo, frame string
		code        int
		diag        string
	}{
		{"relative", "", 2, "INVALID_ARGUMENTS"}, {root, "GO", 1, ""}, {root, "NO\n", 1, ""}, {root, "GO\n", 1, "INTERNAL_ERROR"},
	} {
		process := exec.CommandContext(t.Context(), exe, "--", c.repo, "private malformed receipt")
		process.Dir, process.Env = root, env
		process.Stdin = strings.NewReader(c.frame)
		var out, diagnostics bytes.Buffer
		process.Stdout, process.Stderr = &out, &diagnostics
		err := process.Run()
		var exit *exec.ExitError
		if !errors.As(err, &exit) || exit.ExitCode() != c.code || out.Len() != 0 || strings.Contains(diagnostics.String(), "private") || c.diag == "" && diagnostics.Len() != 0 || !strings.Contains(diagnostics.String(), c.diag) {
			t.Errorf("frame %q: %v stdout %q stderr %q", c.frame, err, &out, &diagnostics)
		}
	}
}
