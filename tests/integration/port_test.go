package integration

import (
	"bytes"
	"os"
	"os/exec"
	"regexp"
	"testing"

	"bbx-go/internal/check/report"
)

// A port scenario runs within the owning box so no integration package needs
// its private implementation. The independent process produces no cover data.
func runPortTest(t *testing.T, pkg, scenario string) {
	t.Helper()
	command := exec.Command("go", "test", "-json", "-count=1", "-run", "^"+regexp.QuoteMeta(scenario)+"$", pkg)
	command.Dir = "../.."
	command.Env = []string{"GOENV=off", "CGO_ENABLED=0", "GOPROXY=off", "GOWORK=off", "GOTOOLCHAIN=local", "GOFLAGS=-mod=readonly -buildvcs=false"}
	for _, name := range []string{"PATH", "HOME", "TMPDIR", "GOCACHE", "GOMODCACHE", "GOPATH"} {
		if value, ok := os.LookupEnv(name); ok {
			command.Env = append(command.Env, name+"="+value)
		}
	}
	var diagnostics bytes.Buffer
	command.Stderr = &diagnostics
	data, err := command.Output()
	if err != nil {
		t.Fatalf("%s %s: %v\n%s\n%s", pkg, scenario, err, diagnostics.String(), data)
	}
	if err := report.Check(pkg, data); err != nil {
		t.Fatalf("%s %s: %v\n%s", pkg, scenario, err, data)
	}
}
