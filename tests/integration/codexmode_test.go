package integration

import (
	"bbx-go/assembly/codexproject"
	"encoding/json"
	"os"
	"os/exec"
	"path/filepath"
	"testing"
)

func TestCodexModeBinary(t *testing.T) {
	dir := t.TempDir()
	bin := filepath.Join(dir, "bbx-codex-mode")
	repo := filepath.Join(dir, "repo")
	build := exec.Command("go", "build", "-o", bin, "./assembly/cmd/bbx-codex-mode")
	build.Dir = "../.."
	build.Env = []string{"GOENV=off", "GOWORK=off", "GOPROXY=off", "GOTOOLCHAIN=local", "CGO_ENABLED=0", "GOFLAGS=-mod=readonly -buildvcs=false"}
	for _, key := range []string{"PATH", "HOME", "TMPDIR", "GOCACHE", "GOMODCACHE", "GOPATH"} {
		if value, ok := os.LookupEnv(key); ok {
			build.Env = append(build.Env, key+"="+value)
		}
	}
	if data, err := build.CombinedOutput(); err != nil {
		t.Fatalf("mode build %v: %s", err, data)
	}
	env := []string{"HOME=" + dir, "PATH=" + os.Getenv("PATH"), "TMPDIR=" + dir, "GIT_CONFIG_NOSYSTEM=1"}
	init := exec.Command("git", "init", "-q", "-b", "main", repo)
	init.Env = env
	if err := init.Run(); err != nil {
		t.Fatal(err)
	}
	current := filepath.Join(dir, ".gemini-codex-runs", "releases", "current")
	for _, name := range []string{codexproject.Entry, codexproject.Prompt} {
		file := filepath.Join(current, name)
		if err := os.MkdirAll(filepath.Dir(file), 0700); err != nil {
			t.Fatal(err)
		}
		mode := os.FileMode(0444)
		if name == codexproject.Entry {
			mode = 0555
		}
		if err := os.WriteFile(file, []byte("offline fixture"), mode); err != nil {
			t.Fatal(err)
		}
	}
	for _, action := range []string{"enable", "status", "disable"} {
		cmd := exec.Command(bin, action, repo)
		cmd.Env = env
		cmd.Dir = dir
		output, err := cmd.CombinedOutput()
		if err != nil {
			t.Fatalf("mode %s %s %v", action, output, err)
		}
		var got struct{ Enabled, Changed bool }
		if err := json.Unmarshal(output, &got); err != nil || got.Enabled != (action != "disable") || got.Changed != (action != "status") || codexproject.IsEnabled(repo, current) != got.Enabled {
			t.Fatalf("%s: %s %v", action, output, err)
		}
	}
}
