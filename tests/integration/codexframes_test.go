package integration

import (
	"encoding/json"
	"os"
	"os/exec"
	"strings"
	"testing"
)

// Exercise the actual oversized-reader to strict-decoder boundary. Integration
// is a separate process and never writes to a unit coverage profile.
func TestCodexFrameStream(t *testing.T) {
	cmd := exec.Command("go", "test", "-count=1", "-json", "-run", "^TestOversizedSiblingFrames$", "./boxes/codex_runner/protocol")
	cmd.Dir = "../.."
	for _, key := range []string{"PATH", "HOME", "TMPDIR", "GOCACHE", "GOPATH", "GOMODCACHE"} {
		cmd.Env = append(cmd.Env, key+"="+os.Getenv(key))
	}
	cmd.Env = append(cmd.Env, "GOTOOLCHAIN=local", "GOENV=off", "CGO_ENABLED=0", "GOPROXY=off", "GOWORK=off", "GOFLAGS=-mod=readonly -buildvcs=false")
	data, err := cmd.CombinedOutput()
	if err != nil {
		t.Fatalf("stream process %v: %s", err, data)
	}
	for line := range strings.Lines(string(data)) {
		var event struct{ Action, Test string }
		if json.Unmarshal([]byte(line), &event) == nil && event.Test == "TestOversizedSiblingFrames" && event.Action == "pass" {
			return
		}
	}
	t.Fatalf("stream check never completed: %s", data)
}
