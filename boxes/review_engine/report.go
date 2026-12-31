// Package reviewengine coordinates branch review against pinned checkout facts.
package reviewengine

import (
	"os"
	"slices"
	"strings"
	"unicode"

	"bbx-go/contracts/policies/reviewpolicy"
	"bbx-go/contracts/primitives/jsonstrict"
	"bbx-go/vocab"
)

func invalidReport(reason string) error {
	return vocab.NewError("review", "INVALID_REVIEW_REPORT", reason)
}

func exactFields(record map[string]any, names []string) bool {
	if len(record) != len(names) {
		return false
	}
	for _, name := range names {
		if _, found := record[name]; !found {
			return false
		}
	}
	return true
}

func strip(text string) string {
	// Python str.strip also treats ASCII information separators as whitespace.
	return strings.TrimFunc(text, func(r rune) bool {
		return unicode.IsSpace(r) || r >= '\x1c' && r <= '\x1f'
	})
}

func nonblank(value any) bool {
	text, _ := value.(string)
	return strip(text) != ""
}

func validStringArray(value any) bool {
	entries, ok := value.([]any)
	for _, item := range entries {
		if _, isString := item.(string); !isString {
			return false
		}
	}
	return ok
}

func validBlocker(item any, severities []string) bool {
	issue, _ := item.(map[string]any)
	if !exactFields(issue, []string{"severity", "title", "location", "fix"}) {
		return false
	}
	for _, text := range issue {
		if !nonblank(text) {
			return false
		}
	}
	return slices.Contains(severities, issue["severity"].(string))
}

// ParseReport applies the same strict schema to new turns and prior archives.
func ParseReport(text string, schema reviewpolicy.ReviewReportSchemaSpec) (map[string]any, error) {
	data, err := jsonstrict.Load([]byte(text), "review")
	if err != nil {
		return nil, invalidReport(err.Error())
	}
	report, object := data.(map[string]any)
	if !object || !exactFields(report, schema.RequiredFields) {
		return nil, invalidReport("Expected exactly ('" + strings.Join(schema.RequiredFields, "', '") + "')")
	}
	verdict := report["verdict"]
	aligned, ok := report["intent_aligned"].(bool)
	if !ok || (verdict != "PASS" && verdict != "ISSUES_FOUND") {
		return nil, invalidReport("Expected a verdict and boolean intent_aligned")
	}
	if verdict == "PASS" && !aligned {
		return nil, invalidReport("PASS requires intent alignment")
	}
	if !nonblank(report["problem_summary"]) {
		return nil, invalidReport("Expected a nonblank problem_summary")
	}
	for _, key := range []string{"assumptions", "open_items"} {
		if !validStringArray(report[key]) {
			return nil, invalidReport("Expected a string array for " + key)
		}
	}
	issues, list := report["issues"].([]any)
	if !list || (len(issues) > 0) != (verdict == "ISSUES_FOUND") {
		return nil, invalidReport("ISSUES_FOUND requires blockers and PASS requires an empty issues array")
	}
	for _, issue := range issues {
		if !validBlocker(issue, schema.BlockingSeverities) {
			return nil, invalidReport("Invalid blocking issue")
		}
	}
	return report, nil
}

// ArchivedReport returns nil when the archive cannot establish reusable evidence.
func ArchivedReport(path string, schema reviewpolicy.ReviewReportSchemaSpec) map[string]any {
	if path == "" {
		return nil
	}
	data, err := os.ReadFile(path)
	if err != nil {
		return nil
	}
	report, _ := ParseReport(string(data), schema)
	return report
}
