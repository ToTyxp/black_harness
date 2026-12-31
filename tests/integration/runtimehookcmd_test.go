package integration

import (
	"bytes"
	"encoding/json"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
)

func TestRuntimeHookProcess(t *testing.T) {
	dir := t.TempDir()
	bin := filepath.Join(dir, "bbx-runtime-hook")
	build := exec.Command("go", "build", "-o", bin, "./assembly/cmd/bbx-runtime-hook")
	build.Dir = "../.."
	build.Env = []string{"GOENV=off", "GOWORK=off", "GOPROXY=off", "GOTOOLCHAIN=local", "CGO_ENABLED=0", "GOFLAGS=-mod=readonly -buildvcs=false"}
	for _, key := range []string{"PATH", "HOME", "TMPDIR", "GOCACHE", "GOMODCACHE", "GOPATH"} {
		if value, ok := os.LookupEnv(key); ok {
			build.Env = append(build.Env, key+"="+value)
		}
	}
	if data, err := build.CombinedOutput(); err != nil {
		t.Fatalf("hook build %v: %s", err, data)
	}
	data, err := os.ReadFile("../fixtures/runtimehookcmd.json")
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Cases []struct {
			Args        []string
			Raw, Stdout string
			Status      int
		}
	}
	if err := json.Unmarshal(data, &fixture); err != nil || len(fixture.Cases) == 0 {
		t.Fatalf("fixture %v", err)
	}
	for _, c := range fixture.Cases {
		command := exec.Command(bin, c.Args...)
		command.Dir = dir
		command.Env = []string{"PATH=" + os.Getenv("PATH"), "HOME=" + dir, "TMPDIR=" + dir, "BBX_LOG_DIR=" + filepath.Join(dir, "logs"), "BBX_CONFIG_DIR=" + filepath.Join(dir, "config")}
		command.Stdin = strings.NewReader(c.Raw)
		var diag bytes.Buffer
		command.Stderr = &diag
		out, err := command.Output()
		if err != nil || command.ProcessState.ExitCode() != c.Status || string(out) != c.Stdout {
			t.Errorf("%v: stdout %q want %q err %v, stderr %s", c.Args, out, c.Stdout, err, diag.String())
		}
	}
}
