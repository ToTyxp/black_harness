package integration

import (
	"encoding/json"
	"os"
	"os/exec"
	"strings"
	"testing"
)

// Run a separate launch handshake against a Go peer. It validates descriptor 3,
// bootstrap projection, process readiness, and bounded error diagnostics.
func TestLocalPoolHandshake(t *testing.T) {
	cmd := exec.Command("go", "test", "-count=1", "-json", "-run", "^TestPrivatePoolLaunch$", "./boxes/codex_runner/transport")
	cmd.Dir = "../.."
	for _, key := range []string{"PATH", "HOME", "TMPDIR", "GOCACHE", "GOPATH", "GOMODCACHE"} {
		cmd.Env = append(cmd.Env, key+"="+os.Getenv(key))
	}
	cmd.Env = append(cmd.Env, "GOTOOLCHAIN=local", "GOENV=off", "CGO_ENABLED=0", "GOPROXY=off", "GOWORK=off", "GOFLAGS=-mod=readonly -buildvcs=false")
	data, err := cmd.CombinedOutput()
	if err != nil {
		t.Fatalf("handshake process %v: %s", err, data)
	}
	for line := range strings.Lines(string(data)) {
		var event struct{ Action, Test string }
		if json.Unmarshal([]byte(line), &event) == nil && event.Test == "TestPrivatePoolLaunch" && event.Action == "pass" {
			return
		}
	}
	t.Fatalf("handshake never completed: %s", data)
}
