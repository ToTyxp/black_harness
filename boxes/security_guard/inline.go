package securityguard

import (
	"errors"
	"slices"

	"bbx-go/contracts/ports/guard"
	"bbx-go/contracts/primitives/batchedits"
	"bbx-go/contracts/primitives/pathrules"
)

const (
	deputyOutside   = "guard:deputy.outside_allow"
	deputyProtected = "guard:deputy.protect"
)

func scopeRules(deputy bool) (outside, protect string) {
	if deputy {
		return deputyOutside, deputyProtected
	}
	return branchProtect, branchProtect
}

func patternStrings(raw any) ([]string, error) {
	if values, ok := raw.([]string); ok {
		return values, nil
	}
	items, ok := raw.([]any)
	if !ok {
		return nil, errors.New("expected path patterns")
	}
	result := make([]string, 0, len(items))
	for _, item := range items {
		value, ok := item.(string)
		if !ok {
			return nil, errors.New("expected a path pattern")
		}
		result = append(result, value)
	}
	return result, nil
}

func protectPatterns(raw any) ([]string, error) {
	if raw == nil {
		return nil, nil
	}
	items, err := patternStrings(raw)
	if err != nil {
		return nil, err
	}
	return NormalizeProtectedGlobs(items)
}

func submitSpecs(raw any) ([]map[string]any, error) {
	items, ok := raw.([]any)
	if !ok || len(items) == 0 {
		return nil, errors.New("Expected inline slices.")
	}
	specs := make([]map[string]any, 0, len(items))
	for _, item := range items {
		spec, ok := item.(map[string]any)
		if !ok {
			return nil, errors.New("Invalid or ambiguous slice.")
		}
		if nested, found := spec["spec"]; found {
			for key := range spec {
				if key != "slice_id" && key != "read_pins" && key != "spec" {
					return nil, errors.New("Invalid or ambiguous slice.")
				}
			}
			spec, ok = nested.(map[string]any)
			if !ok {
				return nil, errors.New("Invalid slice spec.")
			}
		}
		specs = append(specs, spec)
	}
	return specs, nil
}

func inlineScope(scope map[string]any, patch bool) (pathrules.Scope, []string, error) {
	items, err := patternStrings(scope["allowed"])
	if err != nil {
		return nil, nil, err
	}
	allowed, err := pathrules.CompileScope(items, true)
	if err != nil {
		return nil, nil, err
	}
	local, present := scope["protected"]
	if !present && !patch {
		return allowed, nil, nil
	}
	patterns, err := patternStrings(local)
	if err != nil {
		return nil, nil, err
	}
	protected, err := pathrules.ScopePatterns(patterns)
	return allowed, protected, err
}

func denyTool(reason, rule string) *guard.GuardVerdict {
	v := hostDenial(reason, rule)
	return &v
}

// Both rename endpoints are writes. Protection is the union of branch,
// batch and local rules; none can release a path held by another scope.
func inlineEditDenial(args map[string]any, inherited []string, deputy bool) *guard.GuardVerdict {
	outside, protect := scopeRules(deputy)
	invalid := denyTool("Invalid inline edits or unverifiable slice scope.", outside)
	var specs []map[string]any
	if raw, ok := args["slices"]; ok {
		var err error
		specs, err = submitSpecs(raw)
		if err != nil {
			return invalid
		}
	} else if patch, ok := args["patch"].(map[string]any); ok {
		specs = []map[string]any{patch}
	} else {
		return nil
	}
	batch, err := protectPatterns(args["protect"])
	if err != nil {
		return invalid
	}
	_, patch := args["patch"]
	for _, spec := range specs {
		raw, found := spec["edits"]
		if !found {
			continue
		}
		scope, _ := spec["scope"].(map[string]any)
		allowed, local, err := inlineScope(scope, patch)
		if err != nil {
			return invalid
		}
		protected := slices.Concat(inherited, batch, local)
		edits, err := batchedits.ParseBatchEdits(raw, false)
		if err != nil {
			return invalid
		}
		for _, edit := range edits {
			for _, target := range []*string{&edit.Path, edit.FromPath} {
				if target == nil {
					continue
				}
				owned, err := pathrules.AllowsPath(*target, allowed)
				if !owned || err != nil {
					return denyTool("Inline edit is outside the slice scope.", outside)
				}
				blocked, err := pathrules.MatchesPathGlobs(*target, protected)
				if err != nil {
					return invalid
				}
				if blocked {
					return denyTool("Inline edit targets a protected path.", protect)
				}
			}
		}
	}
	return nil
}
