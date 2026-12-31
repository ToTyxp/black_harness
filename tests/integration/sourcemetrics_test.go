package integration

import (
	"os"
	"path/filepath"
	"slices"
	"testing"

	"bbx-go/contracts/primitives/sourcemetrics"
)

func TestSourceMetricsInWorktree(t *testing.T) {
	root := t.TempDir()
	if err := os.Mkdir(filepath.Join(root, "src"), 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(root, "src", "check.py"), []byte("def f(): return a or b or c\n"), 0600); err != nil {
		t.Fatal(err)
	}
	for link, target := range map[string]string{"alias": "src", "copy.py": "src/check.py"} {
		if err := os.Symlink(target, filepath.Join(root, link)); err != nil {
			t.Fatal(err)
		}
	}
	base := map[string]string{"src/check.py": "def f(): return a or b\n"}
	changed := []string{"src/check.py", "copy.py", "alias/check.py", "../src/check.py"}
	want := []string{"src/check.py (1 line [+0, was 1], max CC=3 [+1, was 2] in f)"}
	if got := sourcemetrics.CollectHotspotAdvisories(root, changed, 4, 2, 3, base); !slices.Equal(got, want) {
		t.Fatalf("source advisories %q want %q", got, want)
	}
}
