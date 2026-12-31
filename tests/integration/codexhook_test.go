package integration

import (
	"bbx-go/assembly/codexhook"
	"bbx-go/assembly/codexproject"
	"bbx-go/contracts/primitives/runtimeenv"
	"bytes"
	"encoding/json"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
)

func TestCodexActiveRelease(t *testing.T) {
	home := runtimeenv.ResolveCanonicalPath(t.TempDir())
	t.Setenv("HOME", home)
	t.Setenv("BBX_RELEASES_DIR", filepath.Join(home, "releases"))
	t.Setenv("CODEX_HOME", filepath.Join(home, ".codex"))
	repo := filepath.Join(home, "repo")
	init := exec.Command("git", "init", "-q", "-b", "main", repo)
	init.Env = []string{"HOME=" + home, "PATH=" + os.Getenv("PATH"), "GIT_CONFIG_NOSYSTEM=1"}
	if err := init.Run(); err != nil {
		t.Fatal(err)
	}
	releases := runtimeenv.ResolveReleasesDir(nil)
	snap := filepath.Join(releases, "active")
	for _, asset := range []string{codexproject.Entry, codexproject.Prompt} {
		path := filepath.Join(snap, asset)
		if err := os.MkdirAll(filepath.Dir(path), 0700); err != nil {
			t.Fatal(err)
		}
		mode := os.FileMode(0444)
		if asset == codexproject.Entry {
			mode = 0555
		}
		if err := os.WriteFile(path, []byte("verified rules"), mode); err != nil {
			t.Fatal(err)
		}
	}
	if err := os.Symlink("active", filepath.Join(releases, "current")); err != nil {
		t.Fatal(err)
	}
	input, err := json.Marshal(map[string]any{"hook_event_name": "SessionStart", "source": "startup", "session_id": "id", "cwd": repo})
	if err != nil {
		t.Fatal(err)
	}
	for _, action := range []string{"enable", "disable"} {
		if _, err := codexproject.Manage(action, repo); err != nil {
			t.Fatal(err)
		}
		var out bytes.Buffer
		err := codexhook.Run([]string{"--event", "SessionStart", "--repo", repo}, bytes.NewReader(input), &out, filepath.Join(snap, codexproject.Entry), func() (codexhook.Runtime, error) {
			return codexhook.Runtime{ConfigDir: filepath.Join(home, "cfg")}, nil
		})
		if err != nil || strings.Contains(out.String(), "verified rules") != (action == "enable") || strings.Contains(out.String(), "systemMessage") != (action == "disable") {
			t.Fatalf("%s response %s %v", action, out.String(), err)
		}
	}
}
