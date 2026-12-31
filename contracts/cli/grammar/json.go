package grammar

import (
	"errors"
	"fmt"
	"slices"
	"strings"

	"bbx-go/contracts/primitives/batchedits"
	"bbx-go/contracts/primitives/jsonstrict"
	"bbx-go/vocab"
)

// jsonOptionError preserves the flag-specific validation text. The process
// boundary reports the original strict JSON error, just like Python __cause__.
type jsonOptionError struct {
	diagnostic string
	cause      error
}

func (e jsonOptionError) Error() string { return e.diagnostic }
func (e jsonOptionError) Unwrap() error { return e.cause }

func StringListOptions() []string {
	return []string{"--allow", "--protect", "--context-refs", "--read-pins", "--lease-ids"}
}

func JSONOptionNames() []string {
	return append(append([]string{"--slices", "--findings"}, StringListOptions()...), "--patch")
}

func ScopeKeys() []string { return []string{"allowed", "protected"} }

func stringsOnly(value any) ([]string, bool) {
	switch items := value.(type) {
	case []string:
		return slices.Clone(items), true
	case []any:
		out := make([]string, len(items))
		for i, item := range items {
			text, ok := item.(string)
			if !ok {
				return nil, false
			}
			out[i] = text
		}
		return out, true
	}
	return nil, false
}

func checkedStrings(flag string, value any) ([]string, error) {
	items, ok := stringsOnly(value)
	if !ok || slices.ContainsFunc(items, func(s string) bool { return strings.TrimSpace(s) == "" }) {
		return nil, fmt.Errorf("%s requires a list of nonempty strings", flag)
	}
	if flag == "--context-refs" {
		for _, ref := range items {
			if _, err := batchedits.ParseContextRef(ref); err != nil {
				return nil, fmt.Errorf("%s: %w", flag, err)
			}
		}
	}
	return items, nil
}

func ValidateStringList(flag string, value any) error {
	_, err := checkedStrings(flag, value)
	return err
}

// ParseStringListOption accepts decoded arrays, JSON arrays and comma-separated paths.
func ParseStringListOption(flag string, raw any) ([]string, error) {
	if text, ok := raw.(string); ok {
		if strings.HasPrefix(strings.TrimSpace(text), "[") {
			value, err := jsonstrict.Load([]byte(text), "cli")
			if err != nil {
				return nil, jsonOptionError{fmt.Sprintf("%s requires a valid JSON array: %s", flag, err.(*vocab.BbxError).Code), err}
			}
			raw = value
		} else {
			items := strings.Split(text, ",")
			for i := range items {
				items[i] = strings.TrimSpace(items[i])
			}
			raw = items
		}
	}
	return checkedStrings(flag, raw)
}

func validateSliceInput(flag string, object map[string]any) error {
	if edits, ok := object["edits"]; ok {
		if _, err := batchedits.ParseBatchEdits(edits, false); err != nil {
			return fmt.Errorf("%s.edits: %w", flag, err)
		}
	}
	if refs, ok := object["context_refs"]; ok {
		if err := ValidateStringList("--context-refs", refs); err != nil {
			return fmt.Errorf("%s.context_refs: %w", flag, err)
		}
	}
	return nil
}

func validatePatch(value any) error {
	object, ok := value.(map[string]any)
	if !ok {
		return errors.New("--patch requires a JSON object")
	}
	if raw, ok := object["scope"]; ok {
		scope, _ := raw.(map[string]any)
		for _, key := range ScopeKeys() {
			if _, ok := stringsOnly(scope[key]); !ok {
				return errors.New("--patch scope requires both allowed and protected arrays of strings")
			}
		}
	}
	return validateSliceInput("--patch", object)
}

// ValidateJSONOption accepts the values produced by jsonstrict.Load.
func ValidateJSONOption(flag string, value any) error {
	if flag == "--patch" {
		return validatePatch(value)
	}
	if slices.Contains(StringListOptions(), flag) {
		if _, ok := stringsOnly(value); !ok {
			return fmt.Errorf("%s requires a JSON array of strings", flag)
		}
		return nil
	}
	items, ok := value.([]any)
	if !ok || slices.ContainsFunc(items, func(item any) bool { _, isObject := item.(map[string]any); return !isObject }) {
		return fmt.Errorf("%s requires a JSON array of objects", flag)
	}
	if flag == "--slices" {
		for i, item := range items {
			name := fmt.Sprintf("%s[%d]", flag, i)
			object := item.(map[string]any)
			if err := validateSliceInput(name, object); err != nil {
				return err
			}
			if spec, ok := object["spec"].(map[string]any); ok {
				if err := validateSliceInput(name+".spec", spec); err != nil {
					return err
				}
			}
		}
	}
	return nil
}

func decodeJSONOption(flag string, raw any) (any, error) {
	if (flag == "--slices" || flag == "--patch") && raw == "-" {
		return raw, nil
	}
	if slices.Contains(StringListOptions(), flag) {
		return ParseStringListOption(flag, raw)
	}
	text, _ := raw.(string)
	value, err := jsonstrict.Load([]byte(text), "cli")
	if err != nil {
		return nil, jsonOptionError{fmt.Sprintf("%s requires valid JSON (%s)", flag, err.(*vocab.BbxError).Code), err}
	}
	return value, ValidateJSONOption(flag, value)
}

func ValidateDecodedOptions(command string, options map[string]any, positionals []string) error {
	if err := ValidateOptionRules(command, options, positionals); err != nil {
		return err
	}
	for _, flag := range JSONOptionNames() {
		if value, ok := options[flag]; ok {
			validate := ValidateJSONOption
			if slices.Contains(StringListOptions(), flag) {
				validate = ValidateStringList
			}
			if err := validate(flag, value); err != nil {
				return err
			}
		}
	}
	return nil
}

func ValidateOptions(command string, options map[string]any, positionals []string) error {
	if err := ValidateOptionRules(command, options, positionals); err != nil {
		return err
	}
	for _, flag := range JSONOptionNames() {
		if raw, ok := options[flag]; ok {
			if _, err := decodeJSONOption(flag, raw); err != nil {
				return err
			}
		}
	}
	return nil
}
