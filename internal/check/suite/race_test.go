package suite

import (
	"bytes"
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strings"
	"testing"
)

func TestRaceCommand(t *testing.T) {
	root := t.TempDir()
	env := []string{"HOME=" + root, "CGO_ENABLED=0", "untouched"}
	cmd := raceCommand(root, env[:2])
	if cmd.Dir != root || !slices.Equal(cmd.Args, []string{"go", "test", "-json", "-count=1", "-race", "./..."}) {
		t.Fatalf("bad race invocation: %s in %s", cmd, cmd.Dir)
	}
	actual := cmd.Environ()
	if !slices.Contains(actual, "CGO_ENABLED=1") || slices.Contains(actual, "CGO_ENABLED=0") {
		t.Fatalf("CGO missing in race process: %v", actual)
	}
	if env[1] != "CGO_ENABLED=0" || env[2] != "untouched" {
		t.Fatalf("modified parent environment: %v", env)
	}
}

func TestRaceToolMissing(t *testing.T) {
	// Keep the ordinary unit test independent of the real race detector.
	root := t.TempDir()
	t.Setenv("PATH", root)
	dir := t.TempDir()
	var out bytes.Buffer
	err := Race(root, []string{"PATH=" + root, "CGO_ENABLED=0"}, dir, &out)
	if !errors.Is(err, exec.ErrNotFound) || !strings.Contains(err.Error(), "-race") {
		t.Fatalf("missing Go tool was not reported: %v", err)
	}
	log, err := os.ReadFile(filepath.Join(dir, "race.jsonl"))
	if err != nil || len(log) != 0 {
		t.Fatalf("unexpected race events %q: %v", log, err)
	}
}
