package batchedits

import (
	"errors"
	"fmt"
	"slices"
	"strings"
	"unicode/utf8"

	"bbx-go/contracts/primitives/pathrules"
)

func ValidBatchEditOps() []string { return []string{"create", "replace", "edit", "delete", "rename"} }

// BatchEdit preserves the distinction between missing text and empty text.
// Codex replies include explicit nulls, whereas inline edits may omit these fields.
type BatchEdit struct {
	Op        string  `json:"op"`
	Path      string  `json:"path"`
	Old       *string `json:"old"`
	New       *string `json:"new"`
	FromPath  *string `json:"from_path"`
	StartLine *int    `json:"start_line"`
	EndLine   *int    `json:"end_line"`
}

func editFields() []string {
	return []string{"op", "path", "old", "new", "from_path", "start_line", "end_line"}
}

func BatchEditItemSchema(requireAll bool) map[string]any {
	required := editFields()
	if !requireAll {
		required = required[:2]
	}
	return map[string]any{
		"type": "object", "additionalProperties": false,
		"required": required,
		"properties": map[string]any{
			"op":         map[string]any{"type": "string", "enum": ValidBatchEditOps()},
			"path":       map[string]any{"type": "string"},
			"old":        map[string]any{"type": []string{"string", "null"}, "description": "For edit, use unique nonempty base text or a one-based inclusive start_line..end_line range."},
			"new":        map[string]any{"type": []string{"string", "null"}, "description": "Full text for create (missing file) or replace (existing file), or edit replacement."},
			"from_path":  map[string]any{"type": []string{"string", "null"}, "description": "Source path for rename only."},
			"start_line": map[string]any{"type": []string{"integer", "null"}, "minimum": 1},
			"end_line":   map[string]any{"type": []string{"integer", "null"}, "minimum": 1},
		},
	}
}

func (e BatchEdit) validateAnchor() error {
	if e.StartLine != nil || e.EndLine != nil {
		if e.Op != "edit" || e.Old != nil {
			return errors.New("Only edit without old accepts a line range")
		}
		return checkRange(e.Path, e.StartLine, e.EndLine)
	}
	if err := checkPath(e.Path); err != nil {
		return err
	}
	if e.Op == "edit" {
		if e.Old == nil || *e.Old == "" || (e.New != nil && *e.Old == *e.New) {
			return errors.New("edit requires a nonempty old anchor and a distinct replacement")
		}
	} else if e.Old != nil {
		return errors.New("Only edit accepts old")
	}
	return nil
}

func (e BatchEdit) Validate() error { return e.validate(true) }

func (e BatchEdit) validate(newIsText bool) error {
	if !slices.Contains(ValidBatchEditOps(), e.Op) {
		return errors.New("Invalid batch edit operation")
	}
	if err := e.validateAnchor(); err != nil {
		return err
	}
	if e.Op == "create" || e.Op == "replace" || e.Op == "edit" {
		if e.New == nil || !newIsText {
			return fmt.Errorf("%s requires new text", e.Op)
		}
	} else if e.New != nil {
		return fmt.Errorf("%s does not accept new", e.Op)
	}
	for _, text := range []*string{e.Old, e.New} {
		if text != nil {
			if strings.ContainsRune(*text, 0) {
				return errors.New("Batch edits require text without NUL")
			}
			if !utf8.ValidString(*text) {
				return errors.New("Batch edits require UTF-8 text")
			}
		}
	}
	if e.Op == "rename" {
		if e.FromPath != nil {
			if err := checkPath(*e.FromPath); err != nil {
				return err
			}
		}
		if e.FromPath == nil || pathrules.Fold(*e.FromPath) == pathrules.Fold(e.Path) {
			return errors.New("rename requires a distinct from_path")
		}
	} else if e.FromPath != nil {
		return errors.New("Only rename accepts from_path")
	}
	return nil
}

func optionalText(raw any) (*string, bool) {
	if raw == nil {
		return nil, true
	}
	s, ok := raw.(string)
	return &s, ok
}

func parseEdit(item any) (BatchEdit, error) {
	row, ok := item.(map[string]any)
	if !ok {
		return BatchEdit{}, errors.New("Expected an edit object")
	}
	for key := range row {
		if !slices.Contains(editFields(), key) {
			return BatchEdit{}, errors.New("Invalid batch edit fields")
		}
	}
	op, hasOp := row["op"].(string)
	path, hasPath := row["path"].(string)
	from, validFrom := optionalText(row["from_path"])
	if !hasOp || !hasPath || !validFrom {
		return BatchEdit{}, errors.New("Invalid batch edit fields")
	}
	// Invalid non-null anchors have the same validation rules as empty
	// anchors, including precedence of operation, path and line errors.
	old, _ := optionalText(row["old"])
	replacement, validNew := optionalText(row["new"])
	e := BatchEdit{op, path, old, replacement, from, boundary(row["start_line"]), boundary(row["end_line"])}
	return e, e.validate(validNew)
}

func ParseBatchEdits(raw any, allowEmpty bool) ([]BatchEdit, error) {
	rows, ok := raw.([]any)
	if !ok || (!allowEmpty && len(rows) == 0) {
		return nil, errors.New("Expected an edits array, nonempty for inline or completed edits")
	}
	edits := make([]BatchEdit, 0, len(rows))
	for _, row := range rows {
		e, err := parseEdit(row)
		if err != nil {
			return nil, err
		}
		edits = append(edits, e)
	}
	if _, err := groupEdits(edits); err != nil {
		return nil, err
	}
	return edits, nil
}

func ValidateBatchEdits(edits []BatchEdit) error {
	_, err := validatedGroups(edits)
	return err
}

func validatedGroups(edits []BatchEdit) ([][]BatchEdit, error) {
	for _, e := range edits {
		if err := e.Validate(); err != nil {
			return nil, err
		}
	}
	return groupEdits(edits)
}

// Preserve input order for error reporting and reserve both rename endpoints.
// Only independent edits to the identical, case-sensitive path may share a file.
func groupEdits(edits []BatchEdit) ([][]BatchEdit, error) {
	index := make(map[string]int)
	reserved := make(map[string]bool)
	var groups [][]BatchEdit
	for _, e := range edits {
		if i, ok := index[e.Path]; ok && groups[i][0].Op == "edit" && e.Op == "edit" {
			groups[i] = append(groups[i], e)
			continue
		}
		for _, p := range []*string{&e.Path, e.FromPath} {
			if p != nil {
				key := pathrules.Fold(*p)
				if reserved[key] {
					return nil, fmt.Errorf("Conflicting batch edits for %s", *p)
				}
				reserved[key] = true
			}
		}
		index[e.Path] = len(groups)
		groups = append(groups, []BatchEdit{e})
	}
	return groups, nil
}
