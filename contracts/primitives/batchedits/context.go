// Package batchedits validates frozen-tree edit batches and one-based
// inclusive context requests. Scope, file modes and persistence belong to OCC.
package batchedits

import (
	"encoding/json"
	"errors"
	"fmt"
	"strconv"
	"strings"
	"unicode"

	"bbx-go/contracts/primitives/pathrules"
	"bbx-go/vocab"
)

func checkPath(raw string) error {
	path, err := pathrules.RepoPath(raw)
	if err != nil {
		return err
	}
	if strings.TrimFunc(path, func(r rune) bool { return unicode.IsSpace(r) || r >= 0x1c && r <= 0x1f }) == "" || pathrules.IsMetadataPath(path) {
		return fmt.Errorf("Invalid file path: %s", vocab.QuoteDiagnostic(path))
	}
	return nil
}

func checkRange(path string, start, end *int) error {
	if err := checkPath(path); err != nil {
		return err
	}
	if strings.ContainsAny(path, "*?:") {
		return errors.New("Expected a literal file path for a line range")
	}
	if start == nil || end == nil || *start < 1 || *start > *end {
		return errors.New("Expected a positive inclusive line range")
	}
	return nil
}

type ContextRef struct {
	Path      string `json:"path"`
	StartLine *int   `json:"start_line"`
	EndLine   *int   `json:"end_line"`
}

func (r ContextRef) Validate() error {
	if r.StartLine != nil || r.EndLine != nil {
		return checkRange(r.Path, r.StartLine, r.EndLine)
	}
	if err := checkPath(r.Path); err != nil {
		return err
	}
	if strings.Contains(r.Path, ":") {
		return errors.New("Expected a path without a line suffix")
	}
	return nil
}

// ContextRead always names a literal file and an explicit closed range.
type ContextRead struct {
	Path      string `json:"path"`
	StartLine int    `json:"start_line"`
	EndLine   int    `json:"end_line"`
}

func (r ContextRead) Validate() error {
	return checkRange(r.Path, &r.StartLine, &r.EndLine)
}

// Inline references use canonical decimal spelling (no leading zeros or sign).
func lineNumber(s string) (int, bool) {
	n, err := strconv.Atoi(s)
	return n, err == nil && n > 0 && strconv.Itoa(n) == s
}

func ParseContextRef(raw any) (ContextRef, error) {
	text, ok := raw.(string)
	if !ok {
		return ContextRef{}, errors.New("Expected a context reference string")
	}
	path, suffix, hasRange := strings.Cut(text, ":")
	ref := ContextRef{Path: path}
	if hasRange {
		first, last, _ := strings.Cut(suffix, "-")
		a, okA := lineNumber(first)
		b, okB := lineNumber(last)
		if !okA || !okB {
			return ContextRef{}, errors.New("Expected path:start-end")
		}
		ref.StartLine, ref.EndLine = &a, &b
	}
	if err := ref.Validate(); err != nil {
		return ContextRef{}, err
	}
	return ref, nil
}

// A missing optional boundary is nil. Invalid supplied values end up as
// zero so checkRange rejects them even when both boundaries are malformed.
func boundary(value any) *int {
	var n int
	switch v := value.(type) {
	case nil:
		return nil
	case int:
		n = v
	case json.Number:
		if line, ok := lineNumber(string(v)); ok {
			n = line
		}
	}
	return &n
}

func ParseContextReads(raw any, allowEmpty bool) ([]ContextRead, error) {
	rows, ok := raw.([]any)
	if !ok || (!allowEmpty && len(rows) == 0) {
		return nil, errors.New("Expected a reads array, nonempty for need_context")
	}
	reads := make([]ContextRead, 0, len(rows))
	for _, item := range rows {
		row, _ := item.(map[string]any)
		path, ok := row["path"].(string)
		first, hasFirst := row["start_line"]
		last, hasLast := row["end_line"]
		if !ok || !hasFirst || !hasLast || len(row) != 3 {
			return nil, errors.New("Expected path, start_line and end_line")
		}
		a, b := boundary(first), boundary(last)
		if err := checkRange(path, a, b); err != nil {
			return nil, err
		}
		reads = append(reads, ContextRead{path, *a, *b})
	}
	return reads, nil
}
