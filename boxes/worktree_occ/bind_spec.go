package worktree_occ

import (
	"maps"
	"strings"

	"bbx-go/boxes/worktree_occ/hooks"
	"bbx-go/contracts/primitives/pathrules"
	"bbx-go/vocab"
)

func ProtectionKeys(patterns []string) (map[string]bool, error) {
	clean, err := pathrules.ScopePatterns(patterns)
	if err != nil {
		return nil, err
	}
	keys := make(map[string]bool, len(clean))
	for _, pattern := range clean {
		// Folding an entire character class can conflate [ß] with [ss].
		if !strings.Contains(pattern, "[") {
			pattern = pathrules.Fold(pattern)
		}
		keys[pattern] = true
	}
	return keys, nil
}

func CoversProtection(value map[string]any, required map[string]bool) bool {
	patterns, ok := specStrings(rowMap(value["scope"])["protected"])
	if !ok {
		return false
	}
	keys, err := ProtectionKeys(patterns)
	if err != nil {
		return false
	}
	for key := range required {
		if !keys[key] {
			return false
		}
	}
	return true
}

func bindEdits(value, scope map[string]any) error {
	edits, _ := value["edits"].([]any)
	for _, edit := range edits {
		row := rowMap(edit)
		for _, field := range []string{"path", "from_path"} {
			path, _ := row[field].(string)
			if path != "" {
				if err := hooks.CheckPath(path, scope); err != nil {
					return vocab.NewError("spec", "BAD_SLICE_SPEC", err.Error())
				}
			}
		}
	}
	return nil
}

// BindSpec overlays immutable branch facts without mutating the input manifest.
func BindSpec(value, run map[string]any) (map[string]any, error) {
	if _, exists := run["contract_version"]; !exists {
		return value, nil
	}
	contract := rowMap(run["branch_contract"])
	value = maps.Clone(value)
	value["instance_id"], value["contract_version"] = run["instance_id"], run["contract_version"]
	if suppliedString(contract["plan"]) || suppliedString(contract["goal"]) {
		for _, field := range []string{"plan", "goal"} {
			delete(value, field)
			if suppliedString(contract[field]) {
				value[field] = contract[field]
			}
		}
	}
	if suppliedString(contract["agy_session_dir"]) {
		value["agy_session_dir"] = contract["agy_session_dir"]
	}
	if suppliedString(run["prior_review"]) {
		value["prior_review"] = run["prior_review"]
	}
	scope := maps.Clone(rowMap(value["scope"]))
	if scope == nil {
		return nil, vocab.NewError("spec", "BAD_SLICE_SPEC", "Missing scope")
	}
	var protected []string
	seen := map[string]bool{}
	for _, raw := range []any{scope["protected"], contract["protect"]} {
		patterns, ok := specStrings(raw)
		if !ok {
			return nil, vocab.NewError("spec", "BAD_SLICE_SPEC", "Invalid branch protection")
		}
		for _, p := range patterns {
			if !seen[p] {
				seen[p] = true
				protected = append(protected, p)
			}
		}
	}
	clean, err := pathrules.ScopePatterns(protected)
	if err != nil {
		return nil, vocab.NewError("spec", "BAD_SLICE_SPEC", err.Error())
	}
	scope["protected"] = specArray(clean)
	if err := bindEdits(value, scope); err != nil {
		return nil, err
	}
	value["scope"] = scope
	return value, nil
}

func PatchedSpec(item, run, patch map[string]any) (map[string]any, error) {
	value, err := SpecFields(rowMap(item["spec"]))
	if err != nil {
		return nil, err
	}
	maps.Copy(value, patch)
	value, err = Spec(value)
	if err != nil {
		return nil, err
	}
	return BindSpec(value, run)
}
