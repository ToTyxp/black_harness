package securityguard_test

import (
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"testing"

	securityguard "bbx-go/boxes/security_guard"
	"bbx-go/vocab"
)

func TestGitFenceHandoff(t *testing.T) {
	dir := t.TempDir()
	cmd := exec.Command("git", "init", "--bare", "--quiet", "--template=", dir)
	cmd.Dir = dir
	cmd.Env = []string{"PATH=" + os.Getenv("PATH"), "HOME=" + dir, "TMPDIR=" + dir, "GIT_CONFIG_NOSYSTEM=1"}
	if out, err := cmd.CombinedOutput(); err != nil {
		t.Fatalf("git init %v: %s", err, out)
	}
	if err := securityguard.CheckGitFence(dir); err != nil {
		t.Fatal(err)
	}
	if err := os.Remove(filepath.Join(dir, "HEAD")); err != nil {
		t.Fatal(err)
	}
	var domain *vocab.BbxError
	if err := securityguard.CheckGitFence(dir); !errors.As(err, &domain) || domain.Code != "GIT_DIRECTORY_DENY" || domain.Phase != "git_fence" {
		t.Fatal(err)
	}
}
