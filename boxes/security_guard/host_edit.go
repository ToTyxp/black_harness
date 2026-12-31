package securityguard

import (
	"errors"
	"path/filepath"
	"slices"
	"strings"

	"bbx-go/contracts/ports/guard"
)

func firstArgument(args map[string]any, keys ...string) (string, bool) {
	for _, key := range keys {
		if value, present := args[key]; present {
			text, ok := value.(string)
			return text, ok
		}
	}
	return "", false
}

func moveEndpoints(targets []string, args map[string]any, cwd, home string) ([][2]string, error) {
	if len(targets) != 2 {
		return nil, errors.New("Move and rename require explicit source and destination paths.")
	}
	names := make(map[string]any)
	for key, v := range args {
		names[strings.ReplaceAll(key, "_", "")] = v
	}
	from, hasFrom := firstArgument(names, "sourcepath", "source", "oldpath", "path")
	to, hasTo := firstArgument(names, "destinationpath", "destination", "newpath", "targetpath")
	if !hasFrom || !hasTo {
		return [][2]string{{targets[0], targets[1]}, {targets[1], targets[0]}}, nil
	}
	src, e1 := Absolute(from, cwd, home)
	dst, e2 := Absolute(to, cwd, home)
	return [][2]string{{src, dst}}, errors.Join(e1, e2)
}

func toolWriteTargets(tool string, targets []string, args map[string]any, cwd, home string) ([]writeTarget, error) {
	var result []writeTarget
	directory := strings.HasSuffix(tool, "_directory")
	if !isMoveTool(tool) {
		for _, path := range targets {
			subtree := directory
			if !subtree && directoryMutation(tool) {
				var err error
				subtree, err = isDirectory(path, false)
				if err != nil {
					return nil, err
				}
			}
			result = append(result, writeTarget{Path: path, Subtree: subtree})
		}
		return result, nil
	}
	pairs, err := moveEndpoints(targets, args, cwd, home)
	if err != nil {
		return nil, err
	}
	for _, pair := range pairs {
		src, dst := pair[0], pair[1]
		tree := directory
		if !tree {
			tree, err = isDirectory(src, true)
		}
		if err != nil {
			return nil, err
		}
		result = append(result, writeTarget{Path: src, Subtree: tree})
		into, err := isDirectory(dst, false)
		if err != nil {
			return nil, err
		}
		if into {
			dst = lexicalJoin(dst, filepath.Base(src))
		}
		if !tree {
			tree, err = isDirectory(dst, false)
		}
		if err != nil {
			return nil, err
		}
		result = append(result, writeTarget{Path: dst, Subtree: tree})
	}
	return result, nil
}

func overlapsChildRoot(path, child string) (bool, error) {
	left, e1 := PathForms(path)
	right, e2 := PathForms(child)
	return slices.ContainsFunc(left, func(name string) bool { return slices.Contains(right, name) }), errors.Join(e1, e2)
}

func branchEditDenial(tool string, targets []writeTarget, status guard.BranchWorktreeStatus, paths ProtectedPaths, scope BranchWriteScope) (*guard.GuardVerdict, error) {
	outside, protect := scopeRules(scope.Role == guard.RoleDeputy)
	if len(targets) == 0 {
		return denyTool("Branch edits require explicit target paths.", outside), nil
	}
	for _, target := range targets {
		if inside, err := Contained(target.Path, status.ChildWT, false); err != nil || !status.Registered || !inside {
			return denyTool("Tool edit target is outside the registered branch worktree.", outside), err
		}
	}
	for _, target := range targets {
		path := target.Path
		if directoryMutation(tool) {
			if same, err := overlapsChildRoot(path, status.ChildWT); err != nil || same {
				return denyTool("Directory changes must target a child of the branch checkout.", outside), err
			}
		}
		named, err := TouchesNamedSlice(path)
		if !named && err == nil {
			named, err = paths.TouchesSliceWorktree(path, false)
		}
		if named || err != nil {
			return denyTool(SliceWorktreeWriteDeny, ""), err
		}
		blocked, err := paths.Touches(path, TouchOptions{IncludeAncestors: true, GitAdmin: true})
		if !blocked && err == nil {
			var inside bool
			inside, err = Contained(path, status.ChildWT, false)
			blocked = !inside
		}
		if blocked || err != nil {
			return denyTool("Tool touches a protected path or leaves the registered branch worktree.", protect), err
		}
		reason, err := scope.Denial(path, status.ChildWT, target.Subtree)
		if reason == outsideAllow {
			return denyTool("Tool writes outside the delegated scope.", outside), nil
		}
		if reason != "" || err != nil {
			return denyTool("Tool writes to a path protected by the branch lock.", protect), err
		}
	}
	return nil, nil
}

func directoryEditDenial(tool string, targets []writeTarget, status *guard.BranchWorktreeStatus, paths ProtectedPaths, scope BranchWriteScope) (*guard.GuardVerdict, error) {
	root := ""
	if status != nil {
		root = status.ChildWT
	}
	for i, target := range targets {
		dst := ""
		if isMoveTool(tool) && i%2 == 0 {
			dst = targets[i+1].Path
		}
		if target.Subtree || dst != "" {
			reason, err := paths.DirectoryDenial(target.Path, root, scope, false, dst, false)
			if reason != "" || err != nil {
				outside, rule := scopeRules(scope.Role == guard.RoleDeputy)
				if reason == outsideAllow {
					rule = outside
				}
				return denyTool(reason, rule), err
			}
		}
	}
	return nil, nil
}

// editTool requires the dispatcher's authenticated identity and already
// checked lexical targets. A move may introduce an additional child path.
func editTool(tool string, args map[string]any, cwd string, paths ProtectedPaths, targets []string, lock *guard.SubagentLock, status *guard.BranchWorktreeStatus) (guard.GuardVerdict, error) {
	initial := targets
	if len(initial) == 0 {
		initial = []string{cwd}
	}
	for _, path := range initial {
		if hit, err := paths.TouchesSliceWorktree(path, false); hit || err != nil {
			return hostDenial(SliceWorktreeWriteDeny, ""), err
		}
	}
	writes, err := toolWriteTargets(tool, targets, args, cwd, paths.Home)
	if err != nil {
		return guard.GuardVerdict{}, err
	}
	scope := DefaultBranchWriteScope()
	if lock != nil {
		if status == nil {
			return hostDenial("Missing branch binding.", branchProtect), nil
		}
		scope, err = writeScope(*lock, *status)
		if err != nil {
			rule, _ := scopeRules(lock.Role == guard.RoleDeputy)
			return hostDenial("Cannot verify branch write scope.", rule), nil
		}
		if denied, err := branchEditDenial(tool, writes, *status, paths, scope); denied != nil {
			return *denied, err
		}
	} else if isMoveTool(tool) {
		for _, target := range writes {
			if hit, err := paths.TouchesSliceWorktree(target.Path, false); hit || err != nil {
				return hostDenial(SliceWorktreeWriteDeny, ""), err
			}
			if hit, err := paths.Touches(target.Path, TouchOptions{IncludeAncestors: true}); hit || err != nil {
				return hostDenial("Tool touches a protected path.", ""), err
			}
		}
	}
	if directoryMutation(tool) {
		if denied, err := directoryEditDenial(tool, writes, status, paths, scope); denied != nil {
			return *denied, err
		}
	}
	return guard.GuardVerdict{Action: guard.VerdictAllow}, nil
}
