package securityguard

import (
	"fmt"
	"slices"

	"bbx-go/contracts/ports/guard"
	"bbx-go/contracts/primitives/pathrules"
)

func coversProtect(required, inherited []string, args map[string]any) (bool, error) {
	batch, err := protectPatterns(args["protect"])
	if err != nil {
		return false, err
	}
	var missing []string
	for _, pattern := range required {
		if !slices.Contains(inherited, pattern) && !slices.Contains(batch, pattern) {
			missing = append(missing, pattern)
		}
	}
	if len(missing) == 0 {
		return true, nil
	}
	raw, present := args["slices"]
	if !present {
		return false, nil
	}
	specs, err := submitSpecs(raw)
	if err != nil {
		return false, err
	}
	for _, spec := range specs {
		scope, _ := spec["scope"].(map[string]any)
		local, err := protectPatterns(scope["protected"])
		if err != nil {
			return false, err
		}
		for _, pattern := range missing {
			if !slices.Contains(local, pattern) {
				return false, nil
			}
		}
	}
	return true, nil
}

func submitGroups(args map[string]any) ([][]string, error) {
	raw, present := args["slices"]
	if !present {
		if data, ok := args["allow"]; ok {
			group, err := patternStrings(data)
			return [][]string{group}, err
		}
		return [][]string{{}}, nil
	}
	specs, err := submitSpecs(raw)
	if err != nil {
		return nil, err
	}
	groups := make([][]string, 0, len(specs))
	for _, spec := range specs {
		scope, _ := spec["scope"].(map[string]any)
		var patterns []string
		if data, found := scope["allowed"]; found {
			patterns, err = patternStrings(data)
			if err != nil {
				return nil, err
			}
		}
		groups = append(groups, patterns)
	}
	return groups, nil
}

func retainedProtection(args map[string]any, lock guard.SubagentLock, status guard.BranchWorktreeStatus) (required []string, ok bool, err error) {
	var inherited []string
	required, err = effectiveProtect(lock, status)
	if err == nil {
		inherited, err = NormalizeProtectedGlobs(status.Protect)
	}
	if err == nil {
		ok, err = coversProtect(required, inherited, args)
	}
	return required, ok, err
}

type submitScopes struct {
	deputy   bool
	required []string
	allowed  pathrules.Scope
	occupied []pathrules.Scope
}

func submitDenial(args map[string]any, lock *guard.SubagentLock, status *guard.BranchWorktreeStatus) (*guard.GuardVerdict, error) {
	deputy := lock != nil && lock.Role == guard.RoleDeputy
	outside, protect := scopeRules(deputy)
	invalid := denyTool("Invalid or unverifiable slice scope.", outside)
	scopes := submitScopes{deputy: deputy}
	if deputy {
		if status == nil {
			return invalid, nil
		}
		required, ok, err := retainedProtection(args, *lock, *status)
		if err != nil {
			return nil, err
		}
		if !ok {
			return denyTool("Submit must retain all protected branch globs.", protect), nil
		}
		scopes.required = required
		scopes.allowed, err = pathrules.CompileScope(status.AllowedScope, true)
		if err != nil {
			return invalid, nil
		}
	}
	// Only active delegations and preceding slices compete here.
	// OCC owns worker replay and makes the final atomic claim.
	if status != nil {
		for _, patterns := range status.ActiveDelegationScopes {
			other, err := pathrules.CompileScope(patterns, true)
			if err != nil {
				return invalid, nil
			}
			scopes.occupied = append(scopes.occupied, other)
		}
	}
	_, hasSlices := args["slices"]
	_, hasAllow := args["allow"]
	if !deputy && len(scopes.occupied) == 0 && !hasSlices && !hasAllow {
		return nil, nil
	}
	groups, err := submitGroups(args)
	if err != nil {
		return invalid, nil
	}
	for _, raw := range groups {
		denial, err := scopes.claim(raw)
		if err != nil {
			return invalid, nil
		}
		if denial != nil {
			return denial, nil
		}
	}
	return nil, nil
}

func (s *submitScopes) claim(raw []string) (*guard.GuardVerdict, error) {
	outside, protect := scopeRules(s.deputy)
	patterns, err := pathrules.ScopePatterns(raw)
	if err != nil {
		return nil, err
	}
	scope, err := pathrules.CompileScope(patterns, true)
	if err != nil {
		return nil, err
	}
	inside := true
	if s.deputy {
		inside, err = pathrules.ScopeContains(s.allowed, scope)
	}
	if err != nil || len(scope) == 0 || !inside {
		return denyTool("Cannot verify slice writes within the available scope.", outside), err
	}
	for i, atom := range scope {
		path := patterns[i]
		blocked := pathrules.IsMetadataPath(path)
		if !blocked && atom.IsLiteralTarget() && len(s.required) > 0 {
			blocked, err = pathrules.MatchesPathGlobs(path, s.required)
		}
		if blocked || err != nil {
			return denyTool("Slice targets a protected path.", protect), err
		}
	}
	for _, other := range s.occupied {
		witness, err := pathrules.WriteScopesOverlap(scope, other)
		if err != nil || witness != "" {
			return denyTool(fmt.Sprintf("Slice write scopes conflict at %s.", witness), protect), err
		}
	}
	s.occupied = append(s.occupied, scope)
	return nil, nil
}
