// Package schema validates decoded JSON values used by policy documents.
package schema

import (
	"fmt"
	"slices"
	"strings"
	"unicode"

	"bbx-go/vocab"
)

// CheckKeys preserves the original object for the caller's field validators.
func CheckKeys(value any, expected []string, field string, optional ...string) (map[string]any, error) {
	obj, ok := value.(map[string]any)
	if !ok {
		return nil, fmt.Errorf("Invalid %s: expected JSON object", field)
	}
	if !validKeys(obj, expected, optional) {
		return nil, fmt.Errorf("Invalid %s: expected %s, optional %s", field, keyList(expected), keyList(optional))
	}
	return obj, nil
}

func validKeys(obj map[string]any, expected, optional []string) bool {
	for _, key := range expected {
		if _, ok := obj[key]; !ok {
			return false
		}
	}
	for key := range obj {
		if strings.ContainsRune(key, 0) || (!slices.Contains(expected, key) && !slices.Contains(optional, key)) {
			return false
		}
	}
	return true
}

// Policy diagnostics use Python's sorted set display, including its quote choice.
func keyList(keys []string) string {
	names := slices.Clone(keys)
	slices.Sort(names)
	names = slices.Compact(names)
	for i, name := range names {
		names[i] = vocab.QuoteDiagnostic(name)
	}
	return "[" + strings.Join(names, ", ") + "]"
}

func stripSpace(r rune) bool {
	// str.strip also recognizes the ASCII information separators.
	return unicode.IsSpace(r) || (0x1c <= r && r <= 0x1f)
}

// NonEmptyStr rejects surrounding whitespace rather than altering the value.
func NonEmptyStr(value any, field string) (string, error) {
	s, ok := value.(string)
	if !ok || s == "" || strings.TrimFunc(s, stripSpace) != s || strings.ContainsRune(s, 0) {
		return "", fmt.Errorf("Invalid %s: expected trimmed non-empty string", field)
	}
	return s, nil
}

// StrTuple returns a private copy. Invalid entries take precedence over duplicates.
func StrTuple(value any, field string) ([]string, error) {
	list, _ := value.([]any)
	if values, ok := value.([]string); ok {
		list = make([]any, len(values))
		for i, s := range values {
			list[i] = s
		}
	}
	if len(list) == 0 {
		return nil, fmt.Errorf("Invalid %s: expected non-empty list", field)
	}
	items := make([]string, len(list))
	seen := make(map[string]bool, len(list))
	for i, v := range list {
		s, err := NonEmptyStr(v, field+"[]")
		if err != nil {
			return nil, err
		}
		items[i] = s
		seen[s] = true
	}
	if len(seen) != len(items) {
		return nil, fmt.Errorf("Invalid %s: duplicate entries", field)
	}
	return items, nil
}
