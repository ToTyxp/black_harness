package worktree_occ

import (
	"errors"
	"io/fs"
	"os"
	"path/filepath"
	"strings"
	"time"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/primitives/atomicio"
	"bbx-go/contracts/primitives/runtimeenv"
	"bbx-go/vocab"
)

const (
	stagingRetention = time.Minute
	probeRetention   = time.Hour
	archiveRetention = vocab.ColdArchiveRetentionSec * time.Second
)

type gcReport map[string]any

func newGCReport() gcReport {
	out := gcReport{"warnings": []any{}, "sealed_instances": []string{}, "historical_worktrees": []string{},
		"orphan_ref_buckets": map[string]int{"active": 0, "disposed": 0, "orphan_reachable": 0, "orphan_unreachable": 0}}
	for _, kind := range []string{"clones", "graphs", "refs", "branches", "children", "directories", "locks", "leases", "archives", "cows", "reviews", "consults", "probes"} {
		out[kind] = []any{}
		out["removed_"+kind] = []string{}
	}
	return out
}

func (out gcReport) add(kind string, row map[string]any) {
	out[kind] = append(out[kind].([]any), row)
}

func (out gcReport) removed(kind, path string) {
	key := "removed_" + kind
	out[key] = append(out[key].([]string), path)
}

func (out gcReport) path(kind, path string, safe, apply bool, remove func(string) error) error {
	out.add(kind, map[string]any{"path": path, "reclaimable": safe})
	if safe && apply {
		if err := remove(path); err != nil {
			return err
		}
		out.removed(kind, path)
	}
	return nil
}

// Only direct, non-symlink children of a real cache directory are candidates.
// Discovery neither creates missing roots nor follows redirects.
func cacheEntries(kind string) (string, []os.DirEntry, error) {
	root, err := runtimeenv.ResolveCacheDir(kind, nil)
	if err != nil {
		return "", nil, err
	}
	info, err := os.Lstat(root)
	if errors.Is(err, os.ErrNotExist) || err == nil && !info.IsDir() {
		return root, nil, nil
	}
	if err != nil {
		return "", nil, err
	}
	entries, err := os.ReadDir(root)
	return root, entries, err
}

func (out gcReport) collectCows(config string, live func() ([]string, error), apply bool) error {
	root, entries, err := cacheEntries(cowCache)
	if err != nil {
		return err
	}
	if config == "" {
		config = runtimeenv.ResolveConfigDir(nil)
	}
	var paths []string
	unlocked := map[string]os.FileInfo{}
	for _, kind := range []string{cowCache, cowStaging} {
		prefix := runtimeenv.SandboxPrefix(kind, config)
		for _, entry := range entries {
			if !entry.IsDir() || !strings.HasPrefix(entry.Name(), prefix) {
				continue
			}
			path := filepath.Join(root, entry.Name())
			paths = append(paths, path)
			info, err := os.Lstat(path)
			if err == nil {
				lock, status, probe := atomicio.TryLockExisting(filepath.Join(path, cowLock))
				err = probe
				if lock != nil {
					defer lock.Close()
				}
				if err == nil && status != "busy" && (kind != cowStaging || time.Since(info.ModTime()) > stagingRetention) {
					unlocked[path] = info
				}
			}
			if err != nil {
				out.add("warnings", map[string]any{"path": path, "detail": err.Error()})
			}
		}
	}
	// Query once, after pinning every available lock. Unknown pool state
	// must retain every candidate even if its lock is missing.
	var active []string
	if live != nil && len(unlocked) > 0 {
		active, err = live()
		if err != nil {
			return err
		}
	}
	protected := map[string]bool{}
	for _, p := range active {
		protected[runtimeenv.ResolveCanonicalPath(p)] = true
	}
	for _, path := range paths {
		canRemove := active != nil && canRemoveCow(path, unlocked[path], protected)
		if err := out.path("cows", path, canRemove, apply, atomicio.RemoveTreeOwned); err != nil {
			return err
		}
	}
	return nil
}

func canRemoveCow(path string, original os.FileInfo, protected map[string]bool) bool {
	current, err := os.Lstat(path)
	return original != nil && err == nil && os.SameFile(original, current) && !protected[runtimeenv.ResolveCanonicalPath(path)] && !protected[runtimeenv.ResolveCanonicalPath(filepath.Join(path, "work"))]
}

func (out gcReport) collectConsults(apply bool) error {
	root, entries, err := cacheEntries(worktree.ConsultArchiveDir)
	if err != nil {
		return err
	}
	for _, e := range entries {
		name := e.Name()
		if !strings.HasPrefix(name, "consult_") || !(strings.HasSuffix(name, ".md") || strings.HasSuffix(name, ".md.partial")) {
			continue
		}
		info, err := e.Info()
		if err != nil || !info.Mode().IsRegular() {
			continue
		}
		if err := out.path("consults", filepath.Join(root, name), time.Since(info.ModTime()) >= archiveRetention, apply, os.Remove); err != nil {
			return err
		}
	}
	return nil
}

func coldTree(path string, cutoff time.Time) bool {
	return filepath.WalkDir(path, func(_ string, d fs.DirEntry, err error) error {
		if err != nil {
			return err
		}
		info, err := d.Info()
		if err != nil || info.ModTime().After(cutoff) {
			return fs.ErrInvalid
		}
		return nil
	}) == nil
}

func (out gcReport) collectCold(cache, prefix, kind string, age time.Duration, sealed map[string]bool, apply bool) error {
	root, entries, err := cacheEntries(cache)
	if err != nil {
		return err
	}
	cutoff := time.Now().Add(-age)
	for _, e := range entries {
		if !e.IsDir() || !strings.HasPrefix(e.Name(), prefix) {
			continue
		}
		path := filepath.Join(root, e.Name())
		eligible := (sealed == nil || sealed[e.Name()]) && coldTree(path, cutoff)
		if err := out.path(kind, path, eligible, apply, atomicio.RemoveTreeOwned); err != nil {
			return err
		}
	}
	return nil
}
