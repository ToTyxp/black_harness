package worktree_occ

import (
	"os"
	"path/filepath"
	"strings"
	"syscall"

	"bbx-go/contracts/primitives/runtimeenv"
	"bbx-go/vocab"
)

func gcLeaseNames(runs []map[string]any) (map[string]bool, error) {
	live := map[string]bool{}
	for _, run := range runs {
		leases, err := OpenInRun(run)
		if err != nil {
			return nil, err
		}
		for _, lease := range leases {
			live[lease.RunID+"+"+lease.SliceID+".json"] = true
		}
	}
	return live, nil
}

func (out gcReport) collectIndexes(state *State, runs []map[string]any, settled map[string]bool, targeted, apply bool) error {
	live, e1 := gcLeaseNames(runs)
	root, e2 := state.Subdir(vocab.LeasesSubdir, false)
	if e1 != nil {
		return e1
	}
	if e2 != nil {
		return e2
	}
	paths, err := Scan(root, "*.json", false)
	if err != nil {
		return err
	}
	for _, path := range paths {
		name := filepath.Base(path)
		rid, _, _ := strings.Cut(name, "+")
		if live[name] || targeted && !settled[rid] {
			continue
		}
		info, err := os.Lstat(path)
		safe := err == nil && info.Mode().IsRegular()
		if err := out.path("leases", path, safe, apply, os.Remove); err != nil {
			return err
		}
	}
	return nil
}

func gcDirs(root, pattern string) ([]string, error) {
	paths, err := Scan(root, pattern, false)
	if err != nil {
		return nil, err
	}
	var dirs []string
	for _, path := range paths {
		if info, err := os.Lstat(path); err == nil && info.IsDir() && runtimeenv.ResolvePath(path) == path {
			dirs = append(dirs, path)
		}
	}
	return dirs, nil
}

func (out gcReport) collectDirectories(state *State, known, settled, selected, active map[string]bool, apply bool) error {
	for _, branches := range []bool{false, true} {
		root, pattern := state.WorkspaceRoot, "*"
		if branches {
			root = filepath.Join(root, ".branches")
			pattern = "inst_*"
		}
		dirs, err := gcDirs(root, pattern)
		if err != nil {
			return err
		}
		for _, path := range dirs {
			name := filepath.Base(path)
			eligible := settled[name] || len(selected) == 0 && !known[name] && name != vocab.ChildWorktreesDir && !strings.HasPrefix(name, ".")
			if branches {
				eligible = !active[name] && (len(selected) == 0 || selected[name])
			}
			if !eligible {
				continue
			}
			entries, err := os.ReadDir(path)
			if err != nil {
				return err
			}
			if len(entries) == 0 {
				if err := out.path("directories", path, true, apply, syscall.Rmdir); err != nil {
					return err
				}
			}
		}
	}
	return nil
}
