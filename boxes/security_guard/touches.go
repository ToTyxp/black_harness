package securityguard

import (
	"maps"
	"path/filepath"
	"slices"
	"strings"

	"bbx-go/contracts/policies/guardpolicy"
	"bbx-go/contracts/primitives/pathrules"
	"bbx-go/contracts/primitives/runtimeenv"
	"bbx-go/vocab"
)

type TouchOptions struct {
	IncludeAncestors bool
	Write            *bool
	GitAdmin         bool
	Patterns         bool
}

func hasMagic(path string) bool { return strings.ContainsAny(path, "*?[") }

// Expand through the last wildcard, keeping an as-yet absent suffix intact.
func globTargets(raw string) []string {
	last := strings.LastIndexAny(raw, "*?[")
	head, tail, _ := strings.Cut(raw[last:], "/")
	pattern := raw[:last] + head
	matches, _ := filepath.Glob(pattern)
	parts := pathParts(pattern)
	var targets []string
	for _, match := range matches {
		// Python glob does not expand a leading wildcard to a hidden entry.
		visible := true
		for i, part := range pathParts(match) {
			if strings.HasPrefix(part, ".") && (i >= len(parts) || !strings.HasPrefix(parts[i], ".")) {
				visible = false
				break
			}
		}
		if visible {
			if tail != "" {
				match += "/" + tail
			}
			targets = append(targets, match)
		}
	}
	return targets
}

func isSlicePath(path string, patterns bool) bool {
	parts := pathParts(path)
	for i, part := range parts {
		if !strings.HasPrefix(pathrules.Fold(part), vocab.WorktreeRootPrefix) && !(patterns && strings.HasPrefix(part, ".") && pathrules.Matches(vocab.WorktreeRootPrefix, part, true)) {
			continue
		}
		rel := parts[i+1:]
		if len(rel) < 2 || pathrules.Fold(rel[0]) != vocab.ChildWorktreesDir || hasMagic(rel[1]) {
			return true
		}
		if pathrules.Fold(rel[1]) == vocab.DelegationWorktreesDir && (len(rel) < 3 || hasMagic(rel[2])) {
			return true
		}
	}
	return false
}

func (r *traversal) isTargetParent(path string) bool {
	for target := range r.targets {
		if Within(target, path) {
			return true
		}
	}
	return false
}

func (p ProtectedPaths) TouchesSliceWorktree(raw string, patterns bool) (bool, error) {
	if !p.ProtectSliceWorktrees {
		return false, nil
	}
	r, err := traverseCheckout(raw, "/")
	if r == nil {
		return true, err
	}
	for target := range r.targets {
		if isSlicePath(target, patterns) {
			return true, nil
		}
	}
	for hop := range r.hops {
		if !r.isTargetParent(hop) && isSlicePath(hop, patterns) {
			return true, nil
		}
	}
	if patterns && hasMagic(raw) {
		for _, match := range globTargets(raw) {
			if found, err := p.TouchesSliceWorktree(match, false); found || err != nil {
				return found, err
			}
		}
	}
	return false, nil
}

func (p ProtectedPaths) deniedSubpath(parts []string, opts TouchOptions) bool {
	for _, subpath := range p.DeniedSubpaths {
		for i := range parts {
			if !opts.IncludeAncestors && i+len(subpath) > len(parts) {
				break
			}
			match := true
			for j, part := range parts[i:min(len(parts), i+len(subpath))] {
				if part != subpath[j] && !(opts.Patterns && hasMagic(part) && pathrules.Matches(subpath[j], part, true)) {
					match = false
					break
				}
			}
			if match {
				return true
			}
		}
	}
	return false
}

func (p ProtectedPaths) IsReadonlyAllowed(raw string) (bool, error) {
	expanded := runtimeenv.ExpandHostUser(raw, p.Home)
	for _, root := range slices.Sorted(maps.Keys(p.ReadonlyRoots)) {
		if allowed, err := Contained(expanded, root, false); allowed || err != nil {
			return allowed, err
		}
	}
	return false, nil
}

func (p ProtectedPaths) turnAllows(raw string, write bool) (bool, error) {
	roots := slices.Clone(p.Turn.WritableRoots)
	if !write {
		roots = append(roots, p.Turn.CWD)
		roots = append(roots, slices.Sorted(maps.Keys(p.ReadonlyRoots))...)
	}
	for _, root := range roots {
		if ok, err := Contained(raw, root, write); ok || err != nil {
			return ok, err
		}
	}
	return false, nil
}

func (p ProtectedPaths) deniedRoots(raw string, write bool) ([]string, error) {
	roots := []string{}
	for root := range p.Roots {
		roots = append(roots, pathrules.Fold(root))
	}
	if write {
		for _, root := range p.Scratch {
			if Within(raw, root) {
				if child, err := StrictChild(raw, root); err != nil || child {
					return roots, err
				}
			}
		}
		for root := range p.ReadonlyRoots {
			roots = append(roots, pathrules.Fold(root))
		}
	}
	return roots, nil
}

func (p ProtectedPaths) otherCheckout(path string) (bool, error) {
	if ok, err := Contained(path, p.Checkout, false); ok || err != nil {
		return false, err
	}
	runs := runtimeenv.ExpandHostUser(guardpolicy.GetGuardPolicy().Paths.RunsRoot, p.Home)
	if Within(path, runtimeenv.ResolvePath(runs)) {
		return true, nil
	}
	bases, err := PathForms(p.Checkout)
	for _, base := range bases {
		parent := filepath.Dir(base)
		if Within(path, parent) && strings.HasPrefix(relativeTo(path, parent), "wt-") {
			return true, nil
		}
	}
	return false, err
}

func matchesAncestor(path string, roots []string) bool {
	for current := path; current != "/"; current = filepath.Dir(current) {
		for _, root := range roots {
			if pathrules.Matches(root, current, true) {
				return true
			}
		}
	}
	return false
}

func (p ProtectedPaths) deniedVariant(path string, opts TouchOptions, write bool, roots []string) (bool, error) {
	folded := pathrules.Fold(path)
	parts := strings.Split(folded, "/")
	if p.deniedSubpath(parts, opts) || opts.GitAdmin && slices.Contains(parts, ".git") {
		return true, nil
	}
	for _, name := range guardpolicy.GetGuardPolicy().Paths.CredentialFilenames {
		if slices.Contains(parts, pathrules.Fold(name)) {
			return true, nil
		}
	}
	if write && (p.Host && pathrules.IsMetadataPath(path) || p.Turn != nil && slices.Contains(parts, ".jj")) {
		return true, nil
	}
	for _, root := range roots {
		if Within(folded, root) {
			return true, nil
		}
	}
	if p.Checkout != "" {
		if other, err := p.otherCheckout(path); other || err != nil {
			return other, err
		}
	}
	return opts.Patterns && hasMagic(folded) && matchesAncestor(path, roots), nil
}

// Touches checks every link substitution as well as the final path.
// An ancestor request implies write access unless the caller explicitly says otherwise.
func (p ProtectedPaths) Touches(raw string, opts TouchOptions) (bool, error) {
	direct, err := PathForms(raw)
	if err != nil {
		return false, err
	}
	write := opts.IncludeAncestors
	if opts.Write != nil {
		write = *opts.Write
	}
	if p.Host && write && opts.Patterns && hasMagic(raw) {
		literal := opts
		literal.Patterns = false
		for _, match := range globTargets(raw) {
			if blocked, err := p.Touches(match, literal); blocked || err != nil {
				return blocked, err
			}
		}
	}
	if p.Turn != nil {
		if ok, err := p.turnAllows(raw, write); !ok || err != nil {
			return !ok, err
		}
		opts.GitAdmin = p.Turn.GitDirAccess != "write"
	}
	roots, err := p.deniedRoots(raw, write)
	if err != nil {
		return false, err
	}
	variants, err := pathVariants(raw, write)
	if err != nil {
		return false, err
	}
	for _, path := range variants {
		if denied, err := p.deniedVariant(path, opts, write, roots); denied || err != nil {
			return denied, err
		}
	}
	if opts.IncludeAncestors {
		for _, path := range direct {
			for _, root := range roots {
				if Within(root, pathrules.Fold(path)) {
					return true, nil
				}
			}
		}
	}
	return false, nil
}
