// Package affected selects unit-test packages from the exact Git tree diff.
package affected

import (
	"fmt"
	"os/exec"
	"slices"
	"strings"

	"bbx-go/internal/check/inventory"
)

// Select accepts a first-parent commit (empty at the root), a tree ID and the
// inventory of that tree. It never reads paths from the current worktree.
func Select(root string, env []string, parent, tree string, packages []inventory.Package) ([]inventory.Package, error) {
	if parent == "" {
		return packages, nil
	}
	// A rename must expose its old path too. A missing owner means the
	// candidate graph alone cannot establish the scope of the deletion.
	cmd := exec.Command("git", "--no-replace-objects", "diff-tree", "-r", "-z", "--no-renames", "--name-only", parent, tree, "--")
	cmd.Dir, cmd.Env = root, env
	out, err := cmd.Output()
	if err != nil {
		return nil, fmt.Errorf("git diff-tree %s %s: %w", parent, tree, err)
	}
	owners := make(map[string]string)
	importers := make(map[string][]string)
	for _, pkg := range packages {
		for _, file := range slices.Concat(pkg.Files, pkg.Declarations, pkg.Tests) {
			// The frozen bbx-go module has a single-component module path.
			_, name, _ := strings.Cut(file, "/")
			owners[name] = pkg.Path
		}
		for _, dep := range pkg.Imports {
			importers[dep] = append(importers[dep], pkg.Path)
		}
	}
	changed, testOnly := make(map[string]bool), make(map[string]bool)
	for name := range strings.SplitSeq(string(out), "\x00") {
		if name == "" || strings.HasSuffix(name, ".md") {
			continue
		}
		pkg, known := owners[name]
		if !known {
			return packages, nil
		}
		if strings.HasSuffix(name, "_test.go") {
			testOnly[pkg] = true
		} else {
			includeImporters(pkg, importers, changed)
		}
	}
	var selected []inventory.Package
	for _, pkg := range packages {
		if changed[pkg.Path] || testOnly[pkg.Path] {
			selected = append(selected, pkg)
		}
	}
	return selected, nil
}

// Test imports may form cycles even when production imports cannot.
func includeImporters(pkg string, importers map[string][]string, seen map[string]bool) {
	if seen[pkg] {
		return
	}
	seen[pkg] = true
	for _, user := range importers[pkg] {
		includeImporters(user, importers, seen)
	}
}
