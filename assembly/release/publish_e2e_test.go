package release

import (
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestPublishPinnedExecutablePair(t *testing.T) {
	base := workspace(t)
	repo, _ := sourceFixture(t, base)
	var tools []object
	for _, name := range frozen(t).Tools {
		tools = append(tools, object{"name": name})
	}
	reply, err := json.Marshal(object{"id": 2, "result": object{"tools": tools}})
	check(t, err)
	for _, name := range []string{"bbx", "bbx-mcp", "bbx-runtime-hook"} {
		write(t, repo+"/assembly/cmd/"+name+"/main.go", fmt.Sprintf(smokePeer, string(reply)))
	}
	sha := commit(t, repo)
	// A pinned publish must neither compile nor copy a subsequent workspace edit.
	write(t, repo+"/assembly/cmd/bbx-mcp/main.go", "invalid Go")
	write(t, repo+"/boxes/conductor/plugin.json", "{}")
	opts := options(base)
	opts.TargetSHA = sha
	var stdout, stderr strings.Builder
	t.Chdir(repo)
	code := Run(t.Context(), []string{"--target-sha", sha, "--releases-dir", opts.ReleasesDir, "--plugins-dir", opts.PluginsDir, "--config-dir", opts.ConfigDir}, &stdout, &stderr, immediateDrain)
	if code != 0 {
		t.Fatal(code, stderr.String())
	}
	var result Receipt
	check(t, json.Unmarshal([]byte(stdout.String()), &result))
	if !result.OK || result.Mode != "publish" || result.TargetSHA != sha || result.Current != opts.links().current {
		t.Fatal(result)
	}
	check(t, ValidateReleaseSnapshot(filepath.Join(opts.ReleasesDir, sha)))
	for _, name := range []string{runtimeBundle, conductorBundle} {
		actual, err := filepath.EvalSymlinks(filepath.Join(opts.PluginsDir, name))
		check(t, err)
		if actual != filepath.Join(opts.ReleasesDir, sha, name) {
			t.Fatalf("mixed snapshot %s", actual)
		}
	}
	entries, err := os.ReadDir(opts.ReleasesDir)
	check(t, err)
	for _, entry := range entries {
		if strings.HasPrefix(entry.Name(), ".staging-") || strings.HasPrefix(entry.Name(), ".trash-") {
			t.Fatal(entry.Name())
		}
	}
}
