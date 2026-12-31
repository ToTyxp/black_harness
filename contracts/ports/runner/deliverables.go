package runner

import (
	"errors"
	"fmt"
	"path"
	"slices"
	"strconv"
	"strings"
)

func ValidDeliverableOps() []string { return []string{"add", "modify", "delete", "rename"} }

type DeliverableItem struct {
	Path     string  `json:"path"`
	Op       string  `json:"op"`
	FromPath *string `json:"from_path"`
}

// Python's error text quotes invalid paths with repr, including embedded controls.
func quotedPath(s string) string {
	if strings.Contains(s, "'") && !strings.Contains(s, "\"") {
		return strconv.Quote(s)
	}
	var b strings.Builder
	b.WriteByte('\'')
	for _, r := range s {
		q := strconv.QuoteRune(r)
		b.WriteString(q[1 : len(q)-1])
	}
	b.WriteByte('\'')
	return b.String()
}

func relativePath(value any, field string) (string, error) {
	s, ok := value.(string)
	if !ok || strings.TrimSpace(s) == "" {
		return "", fmt.Errorf("%s must be a non-empty relative path", field)
	}
	if strings.ContainsAny(s, "\x00\\") || strings.HasPrefix(s, "/") {
		return "", fmt.Errorf("%s must be a repository-relative POSIX path: %s", field, quotedPath(s))
	}
	if path.Clean(s) == "." || slices.Contains(strings.Split(s, "/"), "..") {
		return "", fmt.Errorf("%s contains invalid path segment: %s", field, quotedPath(s))
	}
	if path.Clean(s) != s {
		return "", fmt.Errorf("%s must be normalized relative POSIX path: %s", field, quotedPath(s))
	}
	return s, nil
}

func validDeliverableKeys(entry map[string]any, op string) bool {
	for key := range entry {
		if key != "op" && key != "path" && key != "from_path" {
			return false
		}
	}
	return op == "rename" || entry["from_path"] == nil
}

func parseDeliverable(value any, index int) (DeliverableItem, error) {
	field := fmt.Sprintf("deliverables[%d]", index)
	entry, ok := value.(map[string]any)
	if !ok {
		return DeliverableItem{}, fmt.Errorf("%s must be an object", field)
	}
	op, _ := entry["op"].(string)
	if !slices.Contains(ValidDeliverableOps(), op) {
		return DeliverableItem{}, fmt.Errorf("%s.op must be one of %s", field, strings.Join(ValidDeliverableOps(), ", "))
	}
	if !validDeliverableKeys(entry, op) {
		return DeliverableItem{}, fmt.Errorf("%s has invalid keys for op=%s", field, op)
	}
	dst, err := relativePath(entry["path"], field+".path")
	if err != nil {
		return DeliverableItem{}, err
	}
	item := DeliverableItem{Path: dst, Op: op}
	if op == "rename" {
		src, err := relativePath(entry["from_path"], field+".from_path")
		if err != nil {
			return DeliverableItem{}, err
		}
		if src == dst {
			return DeliverableItem{}, fmt.Errorf("%s.from_path must differ from path", field)
		}
		item.FromPath = &src
	}
	return item, nil
}

func ParseDeliverables(raw any, allowEmpty bool) ([]DeliverableItem, error) {
	entries, ok := raw.([]any)
	if !ok {
		return nil, errors.New("deliverables must be a list of deliverable objects")
	}
	if len(entries) == 0 && !allowEmpty {
		return nil, errors.New("deliverables must be a non-empty list")
	}
	result := make([]DeliverableItem, 0, len(entries))
	seen := make(map[string]bool)
	for i, entry := range entries {
		item, err := parseDeliverable(entry, i)
		if err != nil {
			return nil, err
		}
		if seen[item.Path] {
			return nil, fmt.Errorf("deliverables contains duplicate path: %s", item.Path)
		}
		seen[item.Path] = true
		result = append(result, item)
	}
	return result, nil
}
