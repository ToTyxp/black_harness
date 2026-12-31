package securityguard

import (
	"errors"
	"io/fs"
	"os"
	"path/filepath"
	"strings"

	"bbx-go/contracts/policies/guardpolicy"
	"bbx-go/contracts/primitives/pathrules"
	"bbx-go/vocab"
)

const directoryMetadataDeny = "Directory contains protected metadata or credentials."

func lexicalJoin(base, part string) string {
	if filepath.IsAbs(part) || base == "" {
		return part
	}
	return strings.TrimSuffix(base, "/") + "/" + part
}

func (p ProtectedPaths) LinkDenial(source, link, destination, root string, scope BranchWriteScope, rejectLinks bool) (string, error) {
	targets := []string{source}
	if destination != "" {
		targets = append(targets, lexicalJoin(filepath.Dir(destination), link))
	}
	for _, target := range targets {
		if slice, err := p.TouchesSliceWorktree(target, false); err != nil || slice {
			return SliceWorktreeWriteDeny, err
		}
		if root != "" {
			if reason, err := scope.Denial(target, root, false); reason != "" || err != nil {
				return reason, err
			}
		}
		if touches, err := p.Touches(target, TouchOptions{IncludeAncestors: true}); touches || err != nil {
			return branchGlobDeny, err
		}
		if root != "" {
			if named, err := TouchesNamedSlice(target); named || err != nil {
				return branchGlobDeny, err
			}
		}
	}
	if rejectLinks {
		return branchGlobDeny, nil
	}
	return "", nil
}

func protectedEntry(name string) bool {
	if pathrules.IsMetadataPath(name) {
		return true
	}
	folded := pathrules.Fold(name)
	for _, credential := range guardpolicy.GetGuardPolicy().Paths.CredentialFilenames {
		if folded == pathrules.Fold(credential) {
			return true
		}
	}
	return false
}

type directoryCheck struct {
	paths       ProtectedPaths
	root        string
	scope       BranchWriteScope
	rejectLinks bool
}

func (c directoryCheck) link(parent *os.Root, path, destination string) (string, error) {
	var target string
	var err error
	if parent == nil {
		target, err = os.Readlink(path)
	} else {
		target, err = parent.Readlink(filepath.Base(path))
	}
	if err != nil {
		return "", err
	}
	return c.paths.LinkDenial(path, target, destination, c.root, c.scope, c.rejectLinks)
}

// Use descriptor-relative traversal. Never enter a symlink, even if it points
// into the same checkout. Only slice discovery has a depth limit.
func (c directoryCheck) descend(parent *os.Root, path, destination string, depth int, info fs.FileInfo) (string, error) {
	var dir *os.Root
	var err error
	if parent == nil {
		dir, err = os.OpenRoot(path)
	} else {
		dir, err = parent.OpenRoot(filepath.Base(path))
	}
	if err != nil {
		return "", err
	}
	defer dir.Close()
	opened, err := dir.Stat(".")
	if err != nil || !os.SameFile(opened, info) {
		return "", errors.New("Directory changed during inspection.")
	}
	return c.inspectEntries(dir, path, destination, depth)
}

func (c directoryCheck) inspectEntries(dir *os.Root, path, destination string, depth int) (string, error) {
	entries, err := fs.ReadDir(dir.FS(), ".")
	if err != nil {
		return "", err
	}
	for _, entry := range entries {
		if reason, err := c.member(dir, path, destination, entry.Name(), depth); err != nil || reason != "" {
			return reason, err
		}
	}
	return "", nil
}

func (c directoryCheck) member(dir *os.Root, path, destination, name string, depth int) (string, error) {
	if protectedEntry(name) {
		return directoryMetadataDeny, nil
	}
	info, err := dir.Lstat(name)
	if err != nil {
		return "", err
	}
	child := lexicalJoin(path, name)
	mapped := ""
	if destination != "" {
		mapped = lexicalJoin(destination, name)
	}
	if info.Mode()&os.ModeSymlink != 0 {
		return c.link(dir, child, mapped)
	}
	if !info.IsDir() {
		return "", nil
	}
	if depth > 0 && strings.HasPrefix(pathrules.Fold(name), vocab.WorktreeRootPrefix) {
		return SliceWorktreeWriteDeny, nil
	}
	return c.descend(dir, child, mapped, depth-1, info)
}

func directoryName(path string) string {
	name := strings.TrimRight(path, "/")
	if name == "" {
		name = "/"
	}
	return name
}

func (c directoryCheck) inspect(path, destination string) (string, error) {
	name := directoryName(path)
	info, err := os.Lstat(name)
	if os.IsNotExist(err) {
		return "", nil
	}
	if err != nil {
		return "", err
	}
	if info.Mode()&os.ModeSymlink != 0 {
		if strings.HasSuffix(path, "/") {
			return "Cannot verify directory mutation through a symbolic link.", nil
		}
		if destination != "" || c.rejectLinks {
			return c.link(nil, name, destination)
		}
	}
	if !info.IsDir() {
		return "", nil
	}
	depth := 0
	if c.paths.ProtectSliceWorktrees {
		depth = SliceWorktreeScanMaxDepth
	}
	return c.descend(nil, name, destination, depth, info)
}

func (p ProtectedPaths) DirectoryDenial(raw, root string, scope BranchWriteScope, patterns bool, destination string, rejectLinks bool) (string, error) {
	check := directoryCheck{p, root, scope, rejectLinks}
	if reason, err := check.inspect(raw, destination); reason != "" || err != nil {
		return reason, err
	}
	if patterns && hasMagic(raw) {
		for _, match := range globTargets(raw) {
			if _, err := os.Lstat(match); err != nil {
				continue
			}
			if slice, err := p.TouchesSliceWorktree(match, false); slice || err != nil {
				return SliceWorktreeWriteDeny, err
			}
			if root != "" {
				if reason, err := scope.Denial(match, root, false); reason != "" || err != nil {
					return reason, err
				}
			}
			if blocked, err := p.Touches(match, TouchOptions{IncludeAncestors: true}); blocked || err != nil {
				return "Directory mutation targets a protected path.", err
			}
			if reason, err := check.inspect(match, destination); reason != "" || err != nil {
				return reason, err
			}
		}
	}
	return "", nil
}
