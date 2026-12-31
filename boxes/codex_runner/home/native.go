package home

import (
	"fmt"
	"maps"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"unicode"

	"bbx-go/contracts/policies/modelpolicy"
	"bbx-go/contracts/primitives/jsonstrict"
	"bbx-go/vocab"
)

func scalarKeys() []string {
	return []string{"model", "model_provider", "model_reasoning_effort", "model_reasoning_summary", "model_verbosity",
		"service_tier", "profile", "oss_provider", "chatgpt_base_url", "openai_base_url"}
}

func tableKeys() []string { return []string{"model_providers", "profiles"} }

func nativeDefaults(source string) *table {
	data, _ := os.ReadFile(filepath.Join(source, "config.toml"))
	doc := parseTOML(data)
	result := newTable()
	if doc == nil {
		return result
	}
	for _, key := range scalarKeys() {
		value, present := doc.values[key]
		if _, nested := value.(*table); present && !nested {
			result.put(key, value)
		}
	}
	for _, key := range tableKeys() {
		if child, ok := doc.values[key].(*table); ok {
			result.put(key, child)
		}
	}
	return result
}

func nativeSource(source, home string) *table {
	if source == home {
		return newTable()
	}
	return nativeDefaults(source)
}

func effectiveValue(home, key string) string {
	native := nativeDefaults(home)
	profile, hasProfile := native.values["profile"].(string)
	profiles, ok := native.values["profiles"].(*table)
	if ok && hasProfile {
		if selected, ok := profiles.values[profile].(*table); ok && selected.values[key] != nil {
			native = selected
		}
	}
	value, _ := native.values[key].(string)
	return value
}

func InheritedEffort(home string) *string {
	value := effectiveValue(home, "model_reasoning_effort")
	if !slices.Contains(modelpolicy.Default().ReasoningEfforts, value) {
		return nil
	}
	return &value
}

// Python str.strip also treats the four ASCII information separators as space.
func modelWhitespace(r rune) bool { return unicode.IsSpace(r) || r >= 0x1c && r <= 0x1f }

func InheritedModel(home string) *string {
	value := strings.TrimFunc(effectiveValue(home, "model"), modelWhitespace)
	if value == "" {
		return nil
	}
	return &value
}

func quoted(value string) string {
	// JSON's escapes for strings are valid inside a TOML basic string.
	data, _ := jsonstrict.MarshalWith(value, jsonstrict.Options{})
	return string(data)
}

func tomlKey(key string) string {
	if key != "" && strings.IndexFunc(key, func(r rune) bool { return r > 127 || !bareKey(byte(r)) }) < 0 {
		return key
	}
	return quoted(key)
}

func tomlValue(value any) (string, error) {
	switch v := value.(type) {
	case []any:
		items := make([]string, len(v))
		for i, item := range v {
			s, err := tomlValue(item)
			if err != nil {
				return "", err
			}
			items[i] = s
		}
		return "[" + strings.Join(items, ", ") + "]", nil
	case calendar:
		return quoted(v.text), nil
	case *table:
		return quoted(tableRepr(v)), nil
	case []*table:
		return tomlValue(tableItems(v))
	}
	data, err := jsonstrict.MarshalWith(value, jsonstrict.Options{})
	if err != nil {
		return "", fmt.Errorf("Non-finite float in TOML")
	}
	return string(data), nil
}

func emitTable(lines *strings.Builder, path []string, t *table) error {
	var scalars, children []string
	for _, k := range t.order {
		if _, ok := t.values[k].(*table); ok {
			children = append(children, k)
		} else {
			scalars = append(scalars, k)
		}
	}
	if len(path) > 0 && (len(scalars) > 0 || len(children) == 0) {
		fmt.Fprintf(lines, "[%s]\n", strings.Join(path, "."))
	}
	for _, key := range scalars {
		value, err := tomlValue(t.values[key])
		if err != nil {
			return err
		}
		fmt.Fprintf(lines, "%s = %s\n", tomlKey(key), value)
	}
	for _, key := range children {
		nested := t.values[key].(*table)
		if len(path) == 0 && len(nested.order) == 0 {
			continue
		}
		if err := emitTable(lines, append(path, tomlKey(key)), nested); err != nil {
			return err
		}
	}
	return nil
}

func wireValue(value any) (any, error) {
	switch v := value.(type) {
	case calendar:
		return nil, &jsonstrict.StrictJSONError{Message: "Object of type " + v.kind + " is not JSON serializable"}
	case *table:
		obj := make(map[string]any)
		for _, key := range slices.Sorted(maps.Keys(v.values)) {
			item, err := wireValue(v.values[key])
			if err != nil {
				return nil, err
			}
			obj[key] = item
		}
		return obj, nil
	case []*table:
		return wireValue(tableItems(v))
	case []any:
		items := make([]any, len(v))
		for i, val := range v {
			item, err := wireValue(val)
			if err != nil {
				return nil, err
			}
			items[i] = item
		}
		return items, nil
	default:
		return value, nil
	}
}

func tableItems(entries []*table) []any {
	list := make([]any, len(entries))
	for i, v := range entries {
		list[i] = v
	}
	return list
}

// Python's native loader stringifies a dictionary occurring inside an array.
// Ordinary tables are emitted as TOML sections instead.
func tableRepr(value any) string {
	switch v := value.(type) {
	case *table:
		var fields []string
		for _, key := range v.order {
			fields = append(fields, vocab.QuoteDiagnostic(key)+": "+tableRepr(v.values[key]))
		}
		return "{" + strings.Join(fields, ", ") + "}"
	case []*table:
		return tableRepr(tableItems(v))
	case []any:
		items := make([]string, len(v))
		for i, item := range v {
			items[i] = tableRepr(item)
		}
		return "[" + strings.Join(items, ", ") + "]"
	case bool:
		if v {
			return "True"
		}
		return "False"
	case string:
		return vocab.QuoteDiagnostic(v)
	default:
		return fmt.Sprint(v)
	}
}
