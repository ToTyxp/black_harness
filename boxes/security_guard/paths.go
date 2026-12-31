package securityguard

import (
	"errors"
	"path/filepath"
	"strings"

	"bbx-go/contracts/primitives/pathrules"
	"bbx-go/contracts/primitives/runtimeenv"
)

// NormalizeProtectedGlobs preserves classes such as [ß] for the scope tokenizer.
func NormalizeProtectedGlobs(patterns []string) ([]string, error) {
	values, err := pathrules.ScopePatterns(patterns)
	if err != nil {
		return nil, err
	}
	result := []string{}
	seen := make(map[string]bool)
	for _, pattern := range values {
		if !strings.Contains(pattern, "[") {
			pattern = pathrules.Fold(pattern)
		}
		if !seen[pattern] {
			result = append(result, pattern)
			seen[pattern] = true
		}
	}
	return result, nil
}

// Absolute expands the host user's home. A symlink before ".." is significant,
// so do not clean the lexical path before traversing the filesystem.
func Absolute(value, cwd, home string) (string, error) {
	if strings.ContainsRune(value, '\x00') {
		return "", errors.New("NUL in path")
	}
	expanded := runtimeenv.ExpandHostUser(value, home)
	if filepath.IsAbs(expanded) || cwd == "" {
		return expanded, nil
	}
	if strings.HasSuffix(cwd, "/") {
		return cwd + expanded, nil
	}
	return cwd + "/" + expanded, nil
}

// PathForms keeps both the lexical spelling and the link-resolved target.
func PathForms(raw string) ([]string, error) {
	abs, err := filepath.Abs(raw)
	if err == nil && strings.ContainsRune(raw, '\x00') {
		err = errors.New("lstat: embedded null character in path")
	}
	if err != nil {
		return nil, err
	}
	real := runtimeenv.ResolvePath(raw)
	if real == abs {
		return []string{abs}, nil
	}
	return []string{abs, real}, nil
}

func Within(path, root string) bool {
	return path == root || strings.HasPrefix(path, strings.TrimRight(root, "/")+"/")
}
