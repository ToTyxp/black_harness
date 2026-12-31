package securityguard

import (
	"slices"
	"strings"

	"bbx-go/contracts/ports/guard"
	"bbx-go/contracts/primitives/pathrules"
)

const (
	branchGlobDeny = "Command writes to a path protected by the branch lock."
	outsideAllow   = "Command writes outside the delegated scope."
)

// A directory mutation can remove descendants that do not yet exist.
func protectedSubtree(path string, patterns []string) bool {
	depth := strings.Count(path, "/") + 1
	for _, pattern := range patterns {
		parts := strings.Split(pattern, "/")
		parts = parts[:min(len(parts), depth)]
		if i := slices.Index(parts, "**"); i >= 0 {
			parts = parts[:i+1]
		}
		if pathrules.Matches(path, strings.Join(parts, "/"), true) {
			return true
		}
	}
	return false
}

func (s BranchWriteScope) deputyAllowed(path string, subtree bool) (bool, error) {
	if path == "." {
		return false, nil
	}
	if !subtree {
		return pathrules.AllowsPath(path, s.Allowed)
	}
	descendants, err := pathrules.Subtree(path)
	if err != nil {
		return false, err
	}
	allowed, err := pathrules.AllowsPath(path, s.Allowed)
	if err != nil || !allowed {
		return allowed, err
	}
	return pathrules.ScopeContains(s.Allowed, descendants)
}

func (s BranchWriteScope) conflicts(path string) (bool, error) {
	for _, reserved := range s.Reserved {
		if path == "." {
			return true, nil
		}
		conflict, err := pathrules.ConflictsPath(path, reserved)
		if conflict || err != nil {
			return conflict, err
		}
	}
	return false, nil
}

func (s BranchWriteScope) protected(route *traversal, subtree bool) (bool, error) {
	for _, path := range route.relative(false) {
		if path == "." {
			continue
		}
		matched, err := pathrules.MatchesPathGlobs(path, s.Protect)
		if err != nil || matched {
			return matched, err
		}
		if subtree && protectedSubtree(path, s.Protect) {
			return true, nil
		}
	}
	return false, nil
}

// Denial checks delegated ownership before active reservations, then inspects
// all lexical and link-substituted names against the protection patterns.
func (s BranchWriteScope) Denial(raw, root string, subtree bool) (string, error) {
	route, err := traverseCheckout(raw, root)
	if err != nil {
		return "", err
	}
	if route == nil || route.dangling {
		if s.Role == guard.RoleDeputy {
			return outsideAllow, nil
		}
		return branchGlobDeny, nil
	}
	targets := route.relative(true)
	if s.Role == guard.RoleDeputy {
		for _, path := range targets {
			allowed, err := s.deputyAllowed(path, subtree)
			if err != nil {
				return "", err
			}
			if !allowed {
				return outsideAllow, nil
			}
		}
	}
	for _, path := range targets {
		reserved, err := s.conflicts(path)
		if err != nil {
			return "", err
		}
		if reserved {
			return branchGlobDeny, nil
		}
	}
	if len(s.Protect) > 0 {
		blocked, err := s.protected(route, subtree)
		if err != nil {
			return "", err
		}
		if blocked {
			return branchGlobDeny, nil
		}
	}
	return "", nil
}
