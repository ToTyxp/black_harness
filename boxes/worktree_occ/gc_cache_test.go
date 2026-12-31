package worktree_occ

import (
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"slices"
	"testing"
	"time"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/primitives/atomicio"
	"bbx-go/contracts/primitives/runtimeenv"
)

func gcCold(t *testing.T, path string) {
	t.Helper()
	cowOK(t, os.Chtimes(path, time.Unix(1, 0), time.Unix(1, 0)))
}

func readGCFixture(t *testing.T, name string, dst any) {
	t.Helper()
	data, err := os.ReadFile("../../tests/fixtures/" + name + ".json")
	cowOK(t, err)
	cowOK(t, json.Unmarshal(data, dst))
}

func TestGCCacheContract(t *testing.T) {
	var tc struct {
		Cases []struct {
			Name         string
			Cold, Remove bool
		}
	}
	readGCFixture(t, "occgccache", &tc)
	cache := t.TempDir()
	t.Setenv("BBX_CACHE_DIR", cache)
	root := filepath.Join(cache, worktree.ConsultArchiveDir)
	out := newGCReport()
	cowOK(t, out.collectConsults(false))
	cowExistence(t, root, false)
	cowOK(t, os.Mkdir(root, 0700))
	var want []string
	for _, f := range tc.Cases {
		path := filepath.Join(root, f.Name)
		cowOK(t, os.WriteFile(path, nil, 0600))
		if f.Cold {
			gcCold(t, path)
		}
		if f.Remove {
			want = append(want, path)
		}
	}
	link := filepath.Join(root, "consult_20240101_1234.md")
	cowOK(t, os.Symlink(want[0], link))
	cowOK(t, out.collectConsults(false))
	if len(out["consults"].([]any)) != 3 || len(out["removed_consults"].([]string)) != 0 {
		t.Fatalf("preview %+v", out)
	}
	for _, p := range want {
		cowExistence(t, p, true)
	}
	out = newGCReport()
	cowOK(t, out.collectConsults(true))
	slices.Sort(want)
	if got := out["removed_consults"].([]string); !slices.Equal(got, want) {
		t.Fatalf("removed %v want %v", got, want)
	}
	cowExistence(t, link, true)
	for _, f := range tc.Cases {
		cowExistence(t, filepath.Join(root, f.Name), !f.Remove)
	}
}

func TestGCCowLocks(t *testing.T) {
	t.Setenv("BBX_CACHE_DIR", t.TempDir())
	prefix := runtimeenv.SandboxPrefix(cowStaging, runtimeenv.ResolveConfigDir(nil))
	s, err := stageCheckout(cowCache, prefix)
	cowOK(t, err)
	cowOK(t, os.Mkdir(s.Checkout, 0700))
	root := filepath.Dir(s.root)
	gc := func(live func() ([]string, error)) gcReport {
		out := newGCReport()
		cowOK(t, out.collectCows("", live, true))
		return out
	}
	empty := func() ([]string, error) { return []string{}, nil }
	gc(func() ([]string, error) { t.Fatal("queried pool without unlocked candidates"); return nil, nil })
	cowOK(t, s.Close())
	gc(nil)
	gc(func() ([]string, error) { return nil, nil })
	gc(func() ([]string, error) { return []string{s.Checkout}, nil })
	gc(func() ([]string, error) { return []string{s.root}, nil })
	cowOK(t, newGCReport().collectCows(t.TempDir(), empty, true))
	cowExistence(t, s.root, true)
	if err := newGCReport().collectCows("", func() ([]string, error) { return nil, os.ErrPermission }, true); !errors.Is(err, os.ErrPermission) {
		t.Fatal(err)
	}
	stale := filepath.Join(root, prefix+"stale")
	fresh := filepath.Join(root, prefix+"fresh")
	for _, p := range []string{stale, fresh} {
		cowOK(t, os.Mkdir(p, 0700))
	}
	gcCold(t, stale)
	warn := filepath.Join(root, prefix+"bad", cowLock)
	cowOK(t, os.MkdirAll(warn, 0700))
	out := gc(func() ([]string, error) {
		_, status, err := atomicio.TryLockExisting(filepath.Join(s.root, cowLock))
		if status != "busy" || err != nil {
			t.Fatalf("lock at snapshot %q: %v", status, err)
		}
		return []string{}, nil
	})
	if len(out["warnings"].([]any)) != 1 || len(out["removed_cows"].([]string)) != 2 {
		t.Fatalf("inventory %v", out)
	}
	cowExistence(t, s.root, false)
	cowExistence(t, fresh, true)
	cowExistence(t, stale, false)
	cowOK(t, s.MarkStopped())
}

func TestGCReviewRetention(t *testing.T) {
	root := t.TempDir()
	t.Setenv("BBX_CACHE_DIR", root)
	cache := filepath.Join(root, worktree.ReviewArchiveDir)
	for _, name := range []string{"inst_sealed", "inst_unsealed", "inst_recent", "unknown"} {
		dir := filepath.Join(cache, name)
		cowOK(t, os.MkdirAll(dir, 0700))
		file := filepath.Join(dir, "report")
		cowOK(t, os.WriteFile(file, nil, 0600))
		if name != "inst_recent" {
			gcCold(t, file)
		}
		gcCold(t, dir)
	}
	out := newGCReport()
	cowOK(t, out.collectCold(worktree.ReviewArchiveDir, "inst_", "reviews", archiveRetention, map[string]bool{"inst_sealed": true, "inst_recent": true}, true))
	want := filepath.Join(cache, "inst_sealed")
	if !slices.Equal(out["removed_reviews"].([]string), []string{want}) || len(out["reviews"].([]any)) != 3 {
		t.Fatalf("unexpected report %v", out)
	}
	cowExistence(t, want, false)
	if coldTree(want, time.Now()) {
		t.Fatal("removed tree considered cold")
	}
}

func TestGCCacheFailures(t *testing.T) {
	out := newGCReport()
	if _, _, err := cacheEntries(".."); err == nil {
		t.Fatal("invalid cache name accepted")
	}
	cache := t.TempDir()
	notDir := filepath.Join(cache, "file")
	cowOK(t, os.WriteFile(notDir, nil, 0600))
	t.Setenv("BBX_CACHE_DIR", notDir)
	if out.collectConsults(false) == nil || out.collectCows("", nil, false) == nil || out.collectCold("x", "x", "reviews", archiveRetention, nil, false) == nil {
		t.Fatal("cache traversal failure hidden")
	}
	t.Setenv("BBX_CACHE_DIR", cache)
	for _, kind := range []string{worktree.ConsultArchiveDir, cowCache, "bbx-guard"} {
		dir := filepath.Join(cache, kind)
		cowOK(t, os.Mkdir(dir, 0700))
		var run func() error
		switch kind {
		case worktree.ConsultArchiveDir:
			p := filepath.Join(dir, "consult_old.md")
			cowOK(t, os.WriteFile(p, nil, 0600))
			gcCold(t, p)
			run = func() error { return out.collectConsults(true) }
		case cowCache:
			p := filepath.Join(dir, runtimeenv.SandboxPrefix(cowCache, "cfg")+"old")
			cowOK(t, os.Mkdir(p, 0700))
			run = func() error { return out.collectCows("cfg", func() ([]string, error) { return []string{}, nil }, true) }
		default:
			p := filepath.Join(dir, "bbx-merge-probe-test")
			cowOK(t, os.Mkdir(p, 0700))
			gcCold(t, p)
			run = func() error { return out.collectCold(kind, "bbx-merge-probe-", "probes", probeRetention, nil, true) }
		}
		cowOK(t, os.Chmod(dir, 0500))
		err := run()
		cowOK(t, os.Chmod(dir, 0700))
		if err == nil {
			t.Fatalf("ignored removal failure %s", dir)
		}
	}
}
