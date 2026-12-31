package securityguard

import (
	"errors"
	"maps"
	"strings"

	"bbx-go/contracts/cli/mcp"
	"bbx-go/contracts/primitives/runtimeenv"
)

const reviewOutside = "BBX review output must be outside the branch worktree."

func inWorktree(path string) (bool, error) {
	if yes, err := TouchesWorktreeRoot(path); yes || err != nil {
		return yes, err
	}
	return TouchesNamedSlice(path)
}

func bbxFileDenial(command string, operand mcp.PathAccess, cwd string, paths ProtectedPaths, child *string, lead, archive bool) (string, error) {
	path, err := Absolute(operand.Path, cwd, paths.Home)
	if err != nil {
		return "", err
	}
	if operand.Write {
		if hit, err := paths.TouchesSliceWorktree(path, false); hit || err != nil {
			return SliceWorktreeWriteDeny, err
		}
		if hit, err := TouchesReviewArchive(path); err != nil || (hit && !(command == "review" && archive)) {
			return "BBX review archives are reserved for review publication.", err
		}
	}
	const invalid = "BBX file operand touches a protected or invalid path."
	if strings.TrimSpace(operand.Path) == "" {
		return invalid, nil
	}
	if !lead || !operand.Write {
		if hit, err := paths.Touches(path, TouchOptions{IncludeAncestors: operand.Write, GitAdmin: true}); hit || err != nil {
			return invalid, err
		}
	}
	if !operand.Write {
		if hit, err := inWorktree(path); hit || err != nil {
			return "BBX input files must be outside branch and slice worktrees.", err
		}
	} else if command == "review" {
		if hit, err := inWorktree(path); hit || err != nil {
			return reviewOutside, err
		}
		if child != nil {
			if hit, err := TouchesProtectedGlobs(path, *child, []string{"**"}); hit || err != nil {
				return reviewOutside, err
			}
		}
	}
	return "", nil
}

func bbxPathDenial(command string, args map[string]any, cwd string, paths ProtectedPaths, child *string, lead, archive bool) (string, error) {
	raw, present := args["repo"]
	if !present && command == "consult" {
		raw = "."
	}
	if raw != nil && raw != "" {
		repo, ok := raw.(string)
		if !ok {
			return "", errors.New("invalid repository path")
		}
		path, err := Absolute(repo, cwd, paths.Home)
		if err != nil {
			return "", err
		}
		write := command != "exec" && command != "status" && command != "consult"
		if hit, err := paths.Touches(path, TouchOptions{IncludeAncestors: true, Write: &write}); hit || err != nil {
			return "BBX repository contains a protected path.", err
		}
	}
	// The repository has distinct access rules and was handled above.
	files := make(map[string]any, len(args)+1)
	maps.Copy(files, args)
	files["repo"] = nil
	for _, operand := range mcp.HostPathAccess(command, files) {
		if reason, err := bbxFileDenial(command, operand, cwd, paths, child, lead, archive); reason != "" || err != nil {
			return reason, err
		}
	}
	return "", nil
}

// ValidateBBXPaths inspects the direct CLI payload without opening its inputs.
func ValidateBBXPaths(command string, args map[string]any, cwd string, childWT *string, reviewArchive bool) *string {
	if denial := inlineEditDenial(args, nil, false); denial != nil {
		return &denial.Reason
	}
	role := "coordinator"
	if command == "consult" {
		role = "subagent"
	}
	paths, err := ProtectedPathsForHost(runtimeenv.ResolveHostHome(nil), role)
	var reason string
	if err == nil {
		reason, err = bbxPathDenial(command, args, cwd, paths, childWT, false, reviewArchive)
	}
	if err != nil {
		reason = "BBX file operands cannot be verified."
	}
	if reason == "" {
		return nil
	}
	return &reason
}
