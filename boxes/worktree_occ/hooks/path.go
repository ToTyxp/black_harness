// Package hooks shares path, blob and commit rules between worker hooks and host audits.
package hooks

import (
	"errors"
	"fmt"

	"bbx-go/contracts/primitives/pathrules"
)

func patterns(value any) ([]string, error) {
	switch values := value.(type) {
	case []string:
		return values, nil
	case []any:
		result := make([]string, len(values))
		for i, raw := range values {
			s, ok := raw.(string)
			if !ok {
				return nil, errors.New("Invalid scope pattern")
			}
			result[i] = s
		}
		return result, nil
	}
	return nil, errors.New("Scope patterns must be a bounded string array")
}

func protected(path string, scope map[string]any) (bool, error) {
	globs, err := patterns(scope["protected"])
	if err != nil {
		return false, err
	}
	return pathrules.MatchesPathGlobs(path, globs)
}

func CheckPath(path string, scope map[string]any) error {
	if _, err := pathrules.RepoPath(path); err != nil {
		return err
	}
	if pathrules.IsMetadataPath(path) {
		return fmt.Errorf("Managed metadata cannot be committed: %s", path)
	}
	blocked, err := protected(path, scope)
	if err != nil {
		return err
	}
	if blocked {
		return fmt.Errorf("Protected path: %s", path)
	}
	allowed, err := patterns(scope["allowed"])
	if err != nil {
		return err
	}
	compiled, err := pathrules.CompileScope(allowed, true)
	if err != nil {
		return err
	}
	ok, err := pathrules.AllowsPath(path, compiled)
	if err == nil && !ok {
		return fmt.Errorf("Path outside allowed scope: %s", path)
	}
	return err
}
