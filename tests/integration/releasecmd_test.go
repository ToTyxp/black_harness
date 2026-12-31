package integration

import (
	"os"
	"os/exec"
	"path/filepath"
	"testing"

	"bbx-go/contracts/policies/modelpolicy"
)

func TestReleasePolicyCommand(t *testing.T) {
	root := t.TempDir()
	binary := filepath.Join(root, "bbx-release")
	build := exec.Command("go", "build", "-o", binary, "../../assembly/cmd/bbx-release")
	build.Env = []string{"CGO_ENABLED=0", "GOENV=off", "GOPROXY=off", "GOTOOLCHAIN=local", "GOWORK=off", "GOFLAGS=-mod=readonly -buildvcs=false"}
	for _, name := range []string{"PATH", "HOME", "TMPDIR", "GOCACHE", "GOPATH", "GOMODCACHE"} {
		build.Env = append(build.Env, name+"="+os.Getenv(name))
	}
	if out, err := build.CombinedOutput(); err != nil {
		t.Fatalf("build: %v %s", err, out)
	}
	cmd := exec.Command(binary, "--write-policy-dir", root)
	cmd.Env = []string{"HOME=" + root, "TMPDIR=" + root}
	if out, err := cmd.CombinedOutput(); err != nil {
		t.Fatalf("export: %v %s", err, out)
	}
	policy, err := modelpolicy.LoadModelPolicy(filepath.Join(root, "model-policy.json"))
	if err != nil || policy.MaxWorkerTurnSec() != modelpolicy.Default().MaxWorkerTurnSec() {
		t.Fatal("snapshot turn budget", err)
	}
}
