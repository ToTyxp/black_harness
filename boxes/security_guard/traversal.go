package securityguard

import (
	"errors"
	"maps"
	"os"
	"path/filepath"
	"slices"
	"strings"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/primitives/pathrules"
	"bbx-go/contracts/primitives/runtimeenv"
	"bbx-go/vocab"
)

const maxLinkHops = 40

type traversal struct {
	root          string
	targets, hops map[string]struct{}
	dangling      bool
}

func pathParts(raw string) []string {
	return slices.DeleteFunc(strings.Split(raw, "/"), func(s string) bool { return s == "" || s == "." })
}

// Find the actual checkout first. A lexical /tmp or home alias can precede it.
func checkoutEntry(raw, root string) (string, []string) {
	if !filepath.IsAbs(raw) {
		raw = runtimeenv.ResolvePath(".") + "/" + raw
	}
	parts := pathParts(raw)
	if root == "/" {
		return "/", parts
	}
	prefix := "/"
	for i, part := range parts {
		prefix = strings.TrimSuffix(prefix, "/") + "/" + part
		if runtimeenv.ResolvePath(prefix) == root {
			return prefix, parts[i+1:]
		}
	}
	return "", nil
}

func (r *traversal) recordTarget(current string, remaining []string) bool {
	for _, part := range remaining {
		if part == ".." {
			r.hops[current] = struct{}{}
			current = filepath.Dir(current)
			if !Within(current, r.root) {
				return false
			}
			r.hops[current] = struct{}{}
		} else {
			current = filepath.Join(current, part)
		}
	}
	r.targets[current] = struct{}{}
	return true
}

// A link substitution must stay under the same physical or lexical root.
func (r *traversal) follow(child, entry string) (string, []string, error) {
	link, err := os.Readlink(child)
	if err != nil {
		return "", nil, err
	}
	if _, err := os.Stat(child); err != nil {
		r.dangling = true
	}
	current := filepath.Dir(child)
	if filepath.IsAbs(link) {
		base := entry
		if !Within(link, base) {
			base = r.root
		}
		if !Within(link, base) {
			return "", nil, nil
		}
		link = strings.TrimLeft(strings.TrimPrefix(link, base), "/")
		current = r.root
	}
	r.hops[child] = struct{}{}
	r.hops[filepath.Join(current, link)] = struct{}{}
	return current, pathParts(link), nil
}

func traverseCheckout(raw, root string) (*traversal, error) {
	real := runtimeenv.ResolvePath(root)
	entry, remaining := checkoutEntry(raw, real)
	if entry == "" {
		return nil, nil
	}
	r := &traversal{root: real, targets: map[string]struct{}{}, hops: map[string]struct{}{}}
	current := real
	if !r.recordTarget(current, remaining) {
		return nil, nil
	}
	links := 0
	for len(remaining) > 0 {
		part := remaining[0]
		remaining = remaining[1:]
		if part == ".." {
			current = filepath.Dir(current)
			continue // recordTarget has already checked this step.
		}
		child := filepath.Join(current, part)
		info, err := os.Lstat(child)
		if err != nil || info.Mode()&os.ModeSymlink == 0 {
			current = child
			continue
		}
		links++
		if links > maxLinkHops {
			return nil, errors.New("Symbolic link chain is cyclic or exceeds the hop limit.")
		}
		next, parts, err := r.follow(child, entry)
		if next == "" {
			return nil, err
		}
		current, remaining = next, append(parts, remaining...)
		if !r.recordTarget(current, remaining) {
			return nil, nil
		}
	}
	r.targets[current] = struct{}{}
	return r, nil
}

func Contained(raw, root string, write bool) (bool, error) {
	route, err := traverseCheckout(raw, root)
	return route != nil && !(write && route.dangling), err
}

func StrictChild(raw, root string) (bool, error) {
	route, err := traverseCheckout(raw, root)
	if route == nil || route.dangling {
		return false, err
	}
	_, self := route.targets[route.root]
	return !self, nil
}

func (r *traversal) paths(targetsOnly bool) []string {
	all := maps.Clone(r.targets)
	if !targetsOnly {
		maps.Copy(all, r.hops)
	}
	return slices.Sorted(maps.Keys(all))
}

func pathVariants(raw string, write bool) ([]string, error) {
	r, err := traverseCheckout(raw, "/")
	if err != nil {
		return nil, err
	}
	if r == nil || write && r.dangling {
		return nil, errors.New("Cannot verify path through a symbolic link.")
	}
	return r.paths(false), nil
}

func relativeTo(path, base string) string {
	if path == base {
		return "."
	}
	return strings.TrimPrefix(path, strings.TrimRight(base, "/")+"/")
}

func (r *traversal) relative(targetsOnly bool) []string {
	paths := r.paths(targetsOnly)
	for i, path := range paths {
		paths[i] = relativeTo(path, r.root)
	}
	return paths
}

func relativePaths(raw, root string) ([]string, error) {
	r, err := traverseCheckout(raw, root)
	if err != nil {
		return nil, err
	}
	if r != nil {
		return r.relative(false), nil
	}
	// A path outside the checkout can still touch it through a link.
	variants, err := pathVariants(raw, false)
	if err != nil {
		return nil, err
	}
	bases, err := PathForms(root)
	if err != nil {
		return nil, err
	}
	var result []string
	for _, path := range variants {
		for _, base := range bases {
			if Within(path, base) {
				result = append(result, relativeTo(path, base))
			}
		}
	}
	return result, nil
}

func TouchesProtectedGlobs(raw, root string, patterns []string) (bool, error) {
	paths, err := relativePaths(raw, root)
	for _, path := range paths {
		for _, pattern := range patterns {
			if pathrules.Matches(path, pattern, true) {
				return true, nil
			}
		}
	}
	return false, err
}

func touchesComponent(raw string, match func(string) bool) (bool, error) {
	paths, err := pathVariants(raw, false)
	for _, path := range paths {
		for _, part := range pathParts(path) {
			if match(pathrules.Fold(part)) {
				return true, nil
			}
		}
	}
	return false, err
}

func TouchesNamedSlice(raw string) (bool, error) {
	return touchesComponent(raw, func(part string) bool { return strings.HasPrefix(part, "wt-") })
}
func TouchesWorktreeRoot(raw string) (bool, error) {
	return touchesComponent(raw, func(part string) bool { return strings.HasPrefix(part, vocab.WorktreeRootPrefix) })
}
func TouchesReviewArchive(raw string) (bool, error) {
	return touchesComponent(raw, func(part string) bool { return part == worktree.ReviewArchiveDir })
}
