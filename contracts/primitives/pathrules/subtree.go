package pathrules

import "strings"

// Subtree reserves strict descendants of a literal repository path. Unlike
// CompileScope it never interprets wildcard characters in a directory name.
func Subtree(path string) (Scope, error) {
	if _, err := RepoPath(path); err != nil {
		return nil, err
	}
	return Scope{{dirs: strings.Split(Fold(path), "/")}}, nil
}
