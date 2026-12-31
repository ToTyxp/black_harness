package integration

import (
	"bbx-go/assembly/codexproject"
	"bbx-go/contracts/primitives/runtimeenv"
	"os"
	"os/exec"
	"path/filepath"
	"testing"
)

func TestCodexModeIsProjectLocal(t *testing.T) {
	home := t.TempDir()
	t.Setenv("HOME", home)
	repo := filepath.Join(home, "project A")
	cmd := exec.Command("git", "init", "-q", "-b", "main", repo)
	cmd.Env = []string{"HOME=" + home, "PATH=" + os.Getenv("PATH"), "GIT_CONFIG_NOSYSTEM=1"}
	if err := cmd.Run(); err != nil {
		t.Fatal(err)
	}
	current := filepath.Join(runtimeenv.ResolveReleasesDir(nil), "current")
	for _, asset := range []string{codexproject.Entry, codexproject.Prompt} {
		file := filepath.Join(current, asset)
		if err := os.MkdirAll(filepath.Dir(file), 0700); err != nil {
			t.Fatal(err)
		}
		mode := os.FileMode(0444)
		if asset == codexproject.Entry {
			mode = 0555
		}
		if err := os.WriteFile(file, []byte("test fixture"), mode); err != nil {
			t.Fatal(err)
		}
	}
	t.Setenv("GIT_DIR", filepath.Join(home, "other"))
	t.Setenv("GIT_WORK_TREE", home)
	result, err := codexproject.Manage("enable", repo)
	if err != nil || result["enabled"] != true || !codexproject.IsEnabled(repo, current) {
		t.Fatalf("enable %v %v", result, err)
	}
	result, err = codexproject.Manage("disable", repo)
	if err != nil || result["enabled"] != false || codexproject.IsEnabled(repo, current) {
		t.Fatalf("disable %v %v", result, err)
	}
	for _, file := range []string{filepath.Join(home, ".codex"), filepath.Join(repo, ".codex", "config.toml"), filepath.Join(repo, codexproject.Hooks)} {
		if _, err := os.Lstat(file); !os.IsNotExist(err) {
			t.Errorf("unexpected settings %s", file)
		}
	}
}
