package pathrules

import (
	"errors"
	"fmt"
	"slices"
	"strings"
)

// Scope is an ordered set of positive write patterns. An empty leaf denotes
// ownership of strict descendants, never the directory entry itself.
type Scope []ScopeAtom

type ScopeAtom struct {
	dirs, rawDirs []string
	leaf, rawLeaf string
}

func CompileScope(patterns []string, allowBrackets bool) (Scope, error) {
	normalized, err := ScopePatterns(patterns)
	if err != nil {
		return nil, err
	}
	scope := make(Scope, 0, len(normalized))
	for _, p := range normalized {
		parts, raw := strings.Split(Fold(p), "/"), strings.Split(p, "/")
		n := len(parts) - 1
		atom := ScopeAtom{parts[:n], raw[:n], parts[n], raw[n]}
		if !supportedScope(p, atom, allowBrackets) {
			return nil, fmt.Errorf("Unsupported write scope: %s", quoted(p))
		}
		if atom.leaf == "**" {
			atom.leaf, atom.rawLeaf = "", ""
		}
		scope = append(scope, atom)
	}
	return scope, nil
}

func supportedScope(p string, atom ScopeAtom, allowBrackets bool) bool {
	if !allowBrackets && strings.Contains(p, "[") {
		return false
	}
	for _, dir := range atom.dirs {
		if strings.ContainsAny(dir, "*?") {
			return false
		}
	}
	return len(atom.dirs) == 0 || !strings.Contains(atom.leaf, "*") || !strings.Contains(atom.leaf, "?")
}

func (atom ScopeAtom) wildcard() bool {
	return len(atom.dirs) > 0 && strings.ContainsAny(atom.leaf, "*?")
}

func (atom ScopeAtom) hit(parts []string) bool {
	n := len(atom.dirs)
	if len(parts) <= n || !slices.Equal(parts[:n], atom.dirs) {
		return false
	}
	if atom.leaf == "" {
		return true
	}
	if len(parts) != n+1 {
		return false
	}
	if !atom.wildcard() {
		return parts[n] == atom.leaf
	}
	tokens := make([]token, 0, width(atom.leaf))
	for _, r := range atom.leaf {
		tokens = append(tokens, token{ch: r})
	}
	return wildcard(parts[n], tokens, nil, false)
}

func AllowsPath(path string, scope Scope) (bool, error) {
	if _, err := RepoPath(path); err != nil {
		return false, err
	}
	parts := strings.Split(Fold(path), "/")
	for _, atom := range scope {
		if atom.hit(parts) {
			return true, nil
		}
	}
	return false, nil
}

func ConflictsPath(path string, reserved Scope) (bool, error) {
	if _, err := RepoPath(path); err != nil {
		return false, err
	}
	parts := strings.Split(Fold(path), "/")
	for _, atom := range reserved {
		n := len(atom.dirs)
		if atom.hit(parts[:min(n+1, len(parts))]) || len(parts) <= n && slices.Equal(atom.dirs[:len(parts)], parts) {
			return true, nil
		}
	}
	return false, nil
}

// The product budget counts only wildcard searches within the same directory.
func checkProduct(left, right Scope) error {
	widths := make(map[string]int)
	for _, atom := range left {
		if atom.wildcard() {
			widths[strings.Join(atom.dirs, "/")] += 1 + width(atom.leaf)
		}
	}
	cost := 0
	for _, atom := range right {
		cost += widths[strings.Join(atom.dirs, "/")] * (1 + max(width(atom.leaf), 1))
	}
	if cost > maxProduct {
		return errors.New("Write scope product too large")
	}
	return nil
}

func (atom ScopeAtom) covered(outer Scope) bool {
	probe := slices.Clone(atom.dirs)
	if atom.leaf == "" {
		probe = append(probe, "*", "*")
	} else {
		probe = append(probe, atom.leaf)
	}
	variable := len(atom.dirs) != 0 && strings.Contains(atom.leaf, "*")
	for _, other := range outer {
		if (!variable || other.leaf == "" || strings.Contains(other.leaf, "*")) && other.hit(probe) {
			return true
		}
	}
	return false
}

func ScopeContains(outer, inner Scope) (bool, error) {
	if err := checkProduct(outer, inner); err != nil {
		return false, err
	}
	for _, atom := range inner {
		if !atom.covered(outer) {
			return false, nil
		}
	}
	return true, nil
}

func StrictShrink(inner, outer Scope) (bool, error) {
	if len(inner) == 0 {
		return false, nil
	}
	ok, err := ScopeContains(outer, inner)
	if err != nil || !ok {
		return false, err
	}
	reverse, err := ScopeContains(inner, outer)
	return !reverse && err == nil, err
}
