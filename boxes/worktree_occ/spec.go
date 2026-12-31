package worktree_occ

import (
	"fmt"
	"maps"
	"slices"
	"strings"
	"unicode"

	"bbx-go/contracts/policies/modelpolicy"
	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/primitives/batchedits"
	"bbx-go/contracts/primitives/pathrules"
	"bbx-go/vocab"
)

func specTrim(s string) string {
	return strings.TrimFunc(s, func(r rune) bool { return unicode.IsSpace(r) || r >= '\x1c' && r <= '\x1f' })
}

func specOptional(value *string) any {
	if value == nil {
		return nil
	}
	return *value
}

func specArray(values []string) []any {
	out := make([]any, len(values))
	for i, v := range values {
		out[i] = v
	}
	return out
}

func specStrings(raw any) ([]string, bool) {
	if values, ok := raw.([]string); ok {
		return values, true
	}
	values, ok := raw.([]any)
	if !ok {
		return nil, false
	}
	out := make([]string, len(values))
	for i, v := range values {
		if out[i], ok = v.(string); !ok {
			return nil, false
		}
	}
	return out, true
}

// Only range edits include line numbers in request fingerprints and saved specs.
func editRows(edits []batchedits.BatchEdit) []any {
	rows := make([]any, len(edits))
	for i, e := range edits {
		row := map[string]any{"op": e.Op, "path": e.Path, "old": specOptional(e.Old), "new": specOptional(e.New), "from_path": specOptional(e.FromPath)}
		if e.StartLine != nil {
			row["start_line"], row["end_line"] = *e.StartLine, *e.EndLine
		}
		rows[i] = row
	}
	return rows
}

func inlineEdits(raw any) ([]any, error) {
	edits, err := batchedits.ParseBatchEdits(raw, false)
	if err != nil {
		return nil, err
	}
	return editRows(edits), nil
}

func SpecFields(value map[string]any) (map[string]any, error) {
	projected := map[string]any{}
	for _, key := range worktree.SliceSpecFields() {
		if item, ok := value[key]; ok {
			projected[key] = item
		}
	}
	if raw, ok := projected["edits"]; ok {
		rows, err := inlineEdits(raw)
		if err != nil {
			return nil, vocab.NewError("state", "BAD_STATE_RECORD", err.Error())
		}
		projected["edits"] = rows
	}
	return projected, nil
}

func scopeRecord(scope worktree.SliceScope) map[string]any {
	return map[string]any{"allowed": specArray(scope.Allowed), "protected": specArray(scope.Protected)}
}

func SpecDict(value worktree.SliceSpec) (map[string]any, error) {
	if err := value.Validate(); err != nil {
		return nil, err
	}
	raw := map[string]any{
		"intent": value.Intent, "verify_cmd": value.VerifyCmd, "scope": scopeRecord(value.Scope),
		"context_refs": specArray(value.ContextRefs), "goal": value.Goal, "effort": specOptional(value.Effort),
		"agy_session_dir": specOptional(value.AgySessionDir), "plan": specOptional(value.Plan), "prior_review": specOptional(value.PriorReview),
	}
	if len(value.Edits) > 0 {
		raw["edits"] = editRows(value.Edits)
	}
	return raw, nil
}

func specScope(value map[string]any) (map[string]any, error) {
	raw, present := value["scope"]
	source := rowMap(raw)
	if typed, ok := raw.(worktree.SliceScope); ok {
		source = scopeRecord(typed)
	}
	if present && source == nil {
		return nil, fmt.Errorf("Scope uses allowed and protected path arrays")
	}
	for key := range source {
		if key != "allowed" && key != "protected" {
			return nil, fmt.Errorf("Scope uses allowed and protected path arrays")
		}
	}
	scope := map[string]any{}
	for _, key := range []string{"allowed", "protected"} {
		raw, present := source[key]
		patterns, ok := specStrings(raw)
		if present && !ok {
			return nil, fmt.Errorf("Scope uses allowed and protected path arrays")
		}
		clean, err := pathrules.ScopePatterns(patterns)
		if err != nil {
			return nil, err
		}
		if key == "allowed" {
			if _, err := pathrules.CompileScope(clean, false); err != nil {
				return nil, err
			}
		}
		scope[key] = specArray(clean)
	}
	return scope, nil
}

func normalizedSpec(raw map[string]any) (map[string]any, error) {
	known := worktree.SliceSpecFields()
	var unknown []string
	for key := range raw {
		if !slices.Contains(known, key) {
			unknown = append(unknown, key)
		}
	}
	if len(unknown) > 0 {
		slices.Sort(unknown)
		return nil, fmt.Errorf("Unknown slice specification fields: %s", strings.Join(unknown, ", "))
	}
	scope, err := specScope(raw)
	if err != nil {
		return nil, err
	}
	result := map[string]any{"scope": scope}
	for _, key := range []string{"intent", "verify_cmd", "goal"} {
		v, exists := raw[key]
		text, ok := v.(string)
		if exists && !ok {
			return nil, fmt.Errorf("%s must be a string", key)
		}
		text = specTrim(text)
		if text != "" || key != "goal" {
			result[key] = text
		}
	}
	if raw["effort"] != nil {
		effort, ok := raw["effort"].(string)
		if !ok {
			return nil, fmt.Errorf("Invalid worker reasoning effort: %v", raw["effort"])
		}
		chosen, err := modelpolicy.ValidateRoleEffort("worker", &effort)
		if err != nil {
			return nil, err
		}
		if chosen != nil && *chosen != "" {
			result["effort"] = *chosen
		}
	}
	for _, key := range []string{"agy_session_dir", "plan", "prior_review"} {
		if raw[key] != nil {
			text, ok := raw[key].(string)
			if !ok {
				return nil, fmt.Errorf("%s must be a string", key)
			}
			if specTrim(text) != "" {
				result[key] = text
			}
		}
	}
	v, exists := raw["context_refs"]
	refs, ok := specStrings(v)
	if exists && !ok {
		return nil, fmt.Errorf("context_refs must be an array of nonempty strings")
	}
	for _, ref := range refs {
		if specTrim(ref) == "" {
			return nil, fmt.Errorf("context_refs must be an array of nonempty strings")
		}
		if _, err := batchedits.ParseContextRef(ref); err != nil {
			return nil, err
		}
	}
	result["context_refs"] = specArray(refs)
	if rawEdits, ok := raw["edits"]; ok {
		result["edits"], err = inlineEdits(rawEdits)
		if err != nil {
			return nil, err
		}
	}
	return result, nil
}

func Spec(raw any) (map[string]any, error) {
	value := rowMap(raw)
	if typed, ok := raw.(worktree.SliceSpec); ok {
		mapped, err := SpecDict(typed)
		if err != nil {
			return nil, vocab.NewError("spec", "BAD_SLICE_SPEC", err.Error())
		}
		value = mapped
	}
	if value == nil {
		return nil, vocab.NewError("spec", "BAD_SLICE_SPEC", "Expected a slice specification object")
	}
	normalized, err := normalizedSpec(value)
	if err != nil {
		return nil, vocab.NewError("spec", "BAD_SLICE_SPEC", err.Error())
	}
	return normalized, nil
}

func sliceInput(raw map[string]any) (string, any, error) {
	if raw == nil {
		return "", nil, vocab.NewError("batch-init", "INVALID_SLICE", "Expected a slice object")
	}
	id, err := vocab.ParseSliceID(raw["slice_id"], "batch-init")
	if err != nil {
		return "", nil, err
	}
	if nested, ok := raw["spec"]; ok {
		if len(raw) != 2 {
			return "", nil, vocab.NewError("batch-init", "AMBIGUOUS_SPEC", string(id))
		}
		return string(id), nested, nil
	}
	flat := maps.Clone(raw)
	delete(flat, "slice_id")
	return string(id), flat, nil
}

type SliceManifest struct {
	Order []string
	Specs map[string]any
}

func BuildManifest(repo string, inputs []map[string]any, runID string) (SliceManifest, error) {
	manifest := SliceManifest{Specs: map[string]any{}}
	seen := map[string]bool{}
	for _, raw := range inputs {
		id, value, err := sliceInput(raw)
		if err != nil {
			return SliceManifest{}, err
		}
		key := strings.ToLower(id)
		if seen[key] {
			return SliceManifest{}, vocab.NewError("batch-init", "DUPLICATE_SLICE", id)
		}
		if _, err = Git(repo, "check-ref-format", vocab.HeadsPrefix+"work/"+runID+"/"+id); err != nil {
			return SliceManifest{}, err
		}
		spec, err := Spec(value)
		if err != nil {
			return SliceManifest{}, err
		}
		manifest.Specs[id] = spec
		manifest.Order = append(manifest.Order, id)
		seen[key] = true
	}
	if len(inputs) == 0 {
		return SliceManifest{}, vocab.NewError("batch-init", "INVALID_SLICES", "Expected at least one slice")
	}
	return manifest, nil
}

func WorkSlices(inputs []map[string]any, defaultVerifyCmd, agySessionDir *string) ([]map[string]any, error) {
	out := make([]map[string]any, 0, len(inputs))
	for _, raw := range inputs {
		id, value, err := sliceInput(raw)
		if err != nil {
			return nil, err
		}
		if typed, ok := value.(worktree.SliceSpec); ok {
			value, err = SpecDict(typed)
			if err != nil {
				return nil, err
			}
		}
		if row, ok := value.(map[string]any); ok {
			row = maps.Clone(row)
			for key, fallback := range map[string]*string{"verify_cmd": defaultVerifyCmd, "agy_session_dir": agySessionDir} {
				current, isString := row[key].(string)
				if fallback != nil && (row[key] == nil || isString && specTrim(current) == "") {
					row[key] = *fallback
				}
			}
			if agySessionDir != nil && *agySessionDir != "" && row["agy_session_dir"] != *agySessionDir {
				return nil, vocab.NewError("spec", "BAD_SLICE_SPEC", fmt.Sprintf("Slice %s cannot override the batch agy_session_dir", id))
			}
			value = row
		}
		out = append(out, map[string]any{"slice_id": id, "spec": value})
	}
	return out, nil
}
