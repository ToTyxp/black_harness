package sourcemetrics

import (
	"encoding/json"
	"os"
	"path/filepath"
	"slices"
	"testing"
)

func TestSourceMetricsContract(t *testing.T) {
	data, err := os.ReadFile("../../../tests/fixtures/sourcemetrics.json")
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Cases []struct {
			Files, Base          map[string]string
			Changed, Paths, Want []string
			Limits               [3]int
		}
	}
	if err := json.Unmarshal(data, &fixture); err != nil || len(fixture.Cases) == 0 {
		t.Fatalf("source metrics fixture: %v", err)
	}
	for i, c := range fixture.Cases {
		root := t.TempDir()
		for file, source := range c.Files {
			p := filepath.Join(root, file)
			if err := os.MkdirAll(filepath.Dir(p), 0700); err != nil {
				t.Fatal(err)
			}
			if err := os.WriteFile(p, []byte(source), 0600); err != nil {
				t.Fatal(err)
			}
		}
		if paths := HotspotPaths(c.Changed); !slices.Equal(paths, c.Paths) {
			t.Errorf("case %d paths %q want %q", i, paths, c.Paths)
		}
		got := CollectHotspotAdvisories(root, c.Changed, c.Limits[0], c.Limits[1], c.Limits[2], c.Base)
		if !slices.Equal(got, c.Want) {
			t.Errorf("case %d advisories %q want %q", i, got, c.Want)
		}
	}
}

func TestIgnoreUnusableSource(t *testing.T) {
	root := t.TempDir()
	if err := os.WriteFile(filepath.Join(root, "binary.go"), []byte{0xff, '\n', 0xff}, 0600); err != nil {
		t.Fatal(err)
	}
	if err := os.Mkdir(filepath.Join(root, "folder.py"), 0700); err != nil {
		t.Fatal(err)
	}
	got := CollectHotspotAdvisories(root, []string{"binary.go", "folder.py", "absent.go"}, 1, 1, 3, nil)
	if len(got) != 0 {
		t.Fatalf("unexpected advisories %v", got)
	}
}
