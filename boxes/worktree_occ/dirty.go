package worktree_occ

import (
	"maps"
	"os"
	"path"
	"slices"
	"strings"

	"bbx-go/contracts/ports/worktree"
)

func workerPaths() []string { return []string{".", ":(top,exclude).task-tmp", ":(top,exclude).jj"} }

func HiddenTracked(repo string) ([]string, error) {
	files, err := Output(repo, "ls-files", "-v", "-z")
	var hidden []string
	for _, entry := range nulPaths(files) {
		if strings.HasPrefix(entry, "S ") || entry[0] >= 'a' && entry[0] <= 'z' {
			hidden = append(hidden, entry[2:])
		}
	}
	return hidden, err
}

func untracked(repo string, worker bool) ([]string, error) {
	args := []string{"ls-files", "--others", "--directory", "--no-empty-directory"}
	if worker {
		args = append(args, "--exclude-per-directory=.gitignore", "-z", "--")
		args = append(args, workerPaths()...)
	} else {
		args = append(args, "--exclude-standard", "-z", "--", ".")
	}
	data, err := Output(repo, args...)
	return nulPaths(data), err
}

func trustedIgnores(repo, tip string, changed map[string]bool) (map[string]bool, error) {
	tree, err := Output(repo, "ls-tree", "-r", "-z", tip)
	trusted := map[string]bool{}
	for _, row := range nulPaths(tree) {
		header, p, _ := strings.Cut(row, "\t")
		if (strings.HasPrefix(header, "100644 ") || strings.HasPrefix(header, "100755 ")) && path.Base(p) == ".gitignore" && !changed[p] {
			trusted[p] = true
		}
	}
	return trusted, err
}

// An ignore rule is trusted only if it is a positive rule from an unchanged,
// tracked .gitignore in the pinned tree. Local exclusions cannot hide output.
func untrustedIgnored(repo, tip string, changed map[string]bool) ([]string, error) {
	args := []string{"-c", "core.excludesFile=" + os.DevNull, "status", "--porcelain=v1", "-z", "--no-renames", "--untracked-files=normal", "--ignored=matching", "--ignore-submodules=all", "--"}
	status, err := Output(repo, append(args, workerPaths()...)...)
	var paths []string
	for _, entry := range nulPaths(status) {
		p, ignored := strings.CutPrefix(entry, "!! ")
		if ignored && p != ".task-tmp" && !strings.HasPrefix(p, ".task-tmp/") {
			paths = append(paths, p)
		}
	}
	if err != nil || len(paths) == 0 {
		return nil, err
	}
	trusted, err := trustedIgnores(repo, tip, changed)
	if err != nil {
		return nil, err
	}
	return matchIgnores(repo, paths, trusted)
}

func matchIgnores(repo string, paths []string, trusted map[string]bool) ([]string, error) {
	opts := GitOptions{Unchecked: true, Input: []byte(strings.Join(paths, "\x00") + "\x00")}
	res, err := RunGit(repo, opts, "-c", "core.excludesFile="+os.DevNull, "check-ignore", "-v", "-n", "-z", "--no-index", "--stdin")
	if err == nil && res.ReturnCode != 0 && res.ReturnCode != 1 {
		return nil, gitFailure(res, "check-ignore")
	}
	fields := strings.Split(string(res.Stdout), "\x00")
	var untrusted []string
	for len(fields) >= 4 {
		if !trusted[fields[0]] || strings.HasPrefix(fields[2], "!") {
			untrusted = append(untrusted, fields[3])
		}
		fields = fields[4:]
	}
	return untrusted, err
}

func cleanWorkerIndex(repo string) (bool, error) {
	if hidden, err := HiddenTracked(repo); err != nil || len(hidden) != 0 {
		return false, err
	}
	if unmerged, err := Output(repo, "ls-files", "--unmerged", "-z"); err != nil || len(unmerged) != 0 {
		return false, err
	}
	others, err := untracked(repo, true)
	return len(others) == 0, err
}

func cleanIndex(repo string) (bool, error) {
	data, err := Output(repo, "ls-files", "-v", "-z", "--cached", "--others", "--exclude-standard", "--directory", "--no-empty-directory")
	for _, entry := range nulPaths(data) {
		if !strings.HasPrefix(entry, "H ") {
			return false, err
		}
	}
	return err == nil, err
}

func trackedDiff() []string { return []string{"--no-ext-diff", "--ignore-submodules=none"} }

func Clean(repo, expected string, worker bool) (bool, error) {
	if worker {
		if ok, err := cleanWorkerIndex(repo); !ok || err != nil {
			return false, err
		}
		if expected == "" {
			head, err := Head(repo)
			if err != nil {
				return false, err
			}
			expected = head
		}
	} else if ok, err := cleanIndex(repo); !ok || err != nil {
		return false, err
	}
	if expected != "" {
		args := append([]string{"diff", "--cached", "--quiet"}, trackedDiff()...)
		res, err := RunGit(repo, GitOptions{Unchecked: true}, append(args, expected, "--")...)
		if err != nil || res.ReturnCode != 0 {
			return false, err
		}
	}
	args := append([]string{"diff", "--quiet"}, trackedDiff()...)
	res, err := RunGit(repo, GitOptions{Unchecked: true}, append(args, "--")...)
	if err != nil || res.ReturnCode != 0 {
		return false, err
	}
	if !worker {
		return true, nil
	}
	ignored, err := untrustedIgnored(repo, expected, nil)
	return len(ignored) == 0 && err == nil, err
}

func trackedChanges(repo, tip string) (map[string]bool, error) {
	hidden, err := HiddenTracked(repo)
	if err != nil {
		return nil, err
	}
	paths := map[string]bool{}
	for _, p := range hidden {
		paths[p] = true
	}
	for _, rev := range [][]string{nil, {"--cached", tip}} {
		args := append([]string{"diff", "--name-only", "--no-renames", "-z"}, trackedDiff()...)
		data, err := Output(repo, append(append(args, rev...), "--")...)
		if err != nil {
			return nil, err
		}
		for _, p := range nulPaths(data) {
			paths[p] = true
		}
	}
	return paths, nil
}

func foldDirectories(paths map[string]bool, others []string) {
	slices.Sort(others)
	dir := ""
	for _, p := range others {
		if dir != "" && strings.HasPrefix(p, dir) {
			continue
		}
		paths[p] = true
		if strings.HasSuffix(p, "/") {
			dir = p
		}
	}
}

// DirtyPaths reports the full count even when the sorted sample is truncated.
// A negative limit selects the port's configured default.
func DirtyPaths(repo, expected string, worker bool, limit int) ([]string, int, error) {
	if expected == "" {
		head, err := Head(repo)
		if err != nil {
			return nil, 0, err
		}
		expected = head
	}
	paths, err := trackedChanges(repo, expected)
	if err != nil {
		return nil, 0, err
	}
	return dirtySample(repo, expected, worker, paths, limit)
}

func dirtySample(repo, expected string, worker bool, paths map[string]bool, limit int) ([]string, int, error) {
	others, err := untracked(repo, worker)
	if worker && err == nil {
		var ignored []string
		ignored, err = untrustedIgnored(repo, expected, paths)
		others = append(others, ignored...)
	}
	if err != nil {
		return nil, 0, err
	}
	foldDirectories(paths, others)
	all := slices.Sorted(maps.Keys(paths))
	if limit < 0 {
		limit = worktree.DirtyPathsLimit
	}
	return all[:min(len(all), limit)], len(all), nil
}
