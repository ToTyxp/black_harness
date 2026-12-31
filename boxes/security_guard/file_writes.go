package securityguard

import (
	"errors"
	"io/fs"
	"os"
	"path/filepath"
	"strings"

	"bbx-go/contracts/primitives/runtimeenv"
)

const recursiveLinkError = "Cannot verify symbolic links in a recursive copy."

type writeTarget struct {
	Path    string
	Subtree bool
}

func branchWriteDenial(raw, boundary string, paths ProtectedPaths, scope BranchWriteScope, subtree bool) (string, error) {
	if reason, err := pathDenial(raw, paths, boundary, true, true, false, false); reason != "" || err != nil {
		return reason, err
	}
	if slice, err := paths.TouchesSliceWorktree(raw, false); slice || err != nil {
		return SliceWorktreeWriteDeny, err
	}
	if named, err := TouchesNamedSlice(raw); named || err != nil {
		return SliceWorktreeWriteDeny, err
	}
	return scope.Denial(raw, boundary, subtree)
}

func transferTargets(source, destination string, intoDirectory, copying bool) []string {
	if !intoDirectory {
		return []string{destination}
	}
	result := []string{lexicalJoin(destination, filepath.Base(filepath.Clean(source)))}
	if copying && (strings.HasSuffix(source, "/") || strings.HasSuffix(source, "/.") || source == ".") {
		result = append(result, destination)
	}
	return result
}

func isDirectory(path string, missing bool) (bool, error) {
	info, err := os.Stat(path)
	if os.IsNotExist(err) {
		return missing, nil
	}
	return err == nil && info.IsDir(), err
}

func recursiveCopyDirectory(path string) (bool, error) {
	info, err := os.Lstat(directoryName(path))
	if err != nil {
		return false, err
	}
	if info.Mode()&os.ModeSymlink != 0 {
		return false, errors.New(recursiveLinkError)
	}
	return info.IsDir(), nil
}

func copyDescendants(source, target string, context *BranchCommand) ([]writeTarget, error) {
	if linked(target) {
		return nil, errors.New(recursiveLinkError)
	}
	return copyDirectory(nil, directoryName(source), target, context)
}

func linked(path string) bool {
	info, err := os.Lstat(path)
	return err == nil && info.Mode()&os.ModeSymlink != 0
}

func copyDirectory(parent *os.Root, source, target string, context *BranchCommand) ([]writeTarget, error) {
	name := source
	if parent != nil {
		name = filepath.Base(source)
	}
	dir, err := openGitDirectory(parent, name)
	if err != nil {
		return nil, err
	}
	defer dir.Close()
	return mapCopyEntries(dir, source, target, context)
}

func mapCopyEntries(dir *os.Root, source, target string, context *BranchCommand) ([]writeTarget, error) {
	entries, err := fs.ReadDir(dir.FS(), ".")
	if err != nil {
		return nil, err
	}
	var result []writeTarget
	for _, entry := range entries {
		original, child := lexicalJoin(source, entry.Name()), lexicalJoin(target, entry.Name())
		children, err := mapCopyEntry(dir, original, child, context)
		if err != nil {
			return nil, err
		}
		result = append(result, children...)
	}
	return result, nil
}

func mapCopyEntry(dir *os.Root, source, target string, context *BranchCommand) ([]writeTarget, error) {
	name := filepath.Base(source)
	info, err := dir.Lstat(name)
	if err != nil {
		return nil, err
	}
	link := info.Mode()&os.ModeSymlink != 0
	if link && context != nil {
		reason, err := (directoryCheck{paths: context.Paths, root: context.Boundary, scope: context.Scope}).link(dir, source, target)
		if err != nil {
			return nil, err
		}
		if reason != "" {
			return nil, errors.New(reason)
		}
	}
	if link || linked(target) {
		return nil, errors.New(recursiveLinkError)
	}
	result := []writeTarget{{target, info.IsDir()}}
	if !info.IsDir() {
		return result, nil
	}
	children, err := copyDirectory(dir, source, target, context)
	return append(result, children...), err
}

func allowedWriteFlag(program, arg string) bool {
	flags := childWriteFlags[program]
	if _, ok := flags[arg]; ok {
		return true
	}
	if strings.HasPrefix(arg, "--") {
		return false
	}
	for _, flag := range arg[1:] {
		if _, ok := flags["-"+string(flag)]; !ok {
			return false
		}
	}
	return true
}

func writeOperands(program string, args []string, cwd, home string) ([]string, bool, error) {
	var operands []string
	var literal, recursive bool
	for _, arg := range args {
		switch {
		case arg == "--" && !literal:
			literal = true
		case !literal && strings.HasPrefix(arg, "-") && arg != "-":
			if !allowedWriteFlag(program, arg) {
				return nil, false, errors.New("File command option is outside the branch write policy.")
			}
			recursive = recursive || arg == "--recursive" || !strings.HasPrefix(arg, "--") && strings.ContainsAny(arg, "rR")
		case arg == "":
			return nil, false, errors.New("File commands require explicit targets.")
		default:
			name, err := Absolute(arg, cwd, home)
			if err != nil {
				return nil, false, err
			}
			operands = append(operands, name)
		}
	}
	return operands, recursive, nil
}

func transferWrites(source, destination string, moving, recursive bool, context *BranchCommand) ([]writeTarget, error) {
	var directory bool
	var err error
	if !moving && recursive {
		directory, err = recursiveCopyDirectory(source)
	} else {
		directory, err = isDirectory(source, moving)
	}
	if err != nil {
		return nil, err
	}
	intoDir, err := isDirectory(destination, false)
	if err != nil {
		return nil, err
	}
	var writes []writeTarget
	if moving {
		writes = append(writes, writeTarget{source, directory})
	}
	for _, target := range transferTargets(source, destination, intoDir, !moving) {
		writes = append(writes, writeTarget{target, directory})
		if !moving && directory {
			if !recursive {
				return nil, errors.New("Directory copy requires a recursive option.")
			}
			children, err := copyDescendants(source, target, context)
			if err != nil {
				return nil, err
			}
			writes = append(writes, children...)
		}
	}
	return writes, nil
}

func branchWriteTargets(program string, args []string, cwd, boundary string, paths ProtectedPaths, context *BranchCommand) ([]writeTarget, error) {
	operands, recursive, err := writeOperands(program, args, cwd, paths.Home)
	if err != nil {
		return nil, err
	}
	var result []writeTarget
	if program == "cp" || program == "mv" {
		if len(operands) < 2 {
			return nil, errors.New("File transfer requires explicit source and destination paths.")
		}
		last := len(operands) - 1
		for _, source := range operands[:last] {
			reason, err := pathDenial(source, paths, boundary, true, program == "mv", false, false)
			if err != nil {
				return nil, err
			}
			if reason != "" {
				return nil, errors.New(reason)
			}
			writes, err := transferWrites(source, operands[last], program == "mv", recursive, context)
			if err != nil {
				return nil, err
			}
			result = append(result, writes...)
		}
	} else {
		if len(operands) == 0 && program != "tee" {
			return nil, errors.New("File commands require explicit targets.")
		}
		for _, operand := range operands {
			subtree := false
			if program == "rm" && recursive {
				subtree, err = isDirectory(operand, true)
				if err != nil {
					return nil, err
				}
			}
			result = append(result, writeTarget{operand, subtree})
		}
	}
	return result, nil
}

func BranchFileDenial(parsed ParsedSegment, context BranchCommand) (string, error) {
	if context.Mode != "child_wt" {
		return "Shell program is outside the branch policy.", nil
	}
	targets, err := branchWriteTargets(parsed.Program, parsed.Args, parsed.CommandCWD, context.Boundary, context.Paths, &context)
	if err != nil {
		return "", err
	}
	for _, target := range targets {
		if runtimeenv.ResolvePath(target.Path) == runtimeenv.ResolvePath(context.Boundary) {
			return "File commands must target a child of the branch checkout.", nil
		}
		if reason, err := branchWriteDenial(target.Path, context.Boundary, context.Paths, context.Scope, target.Subtree); reason != "" || err != nil {
			return reason, err
		}
	}
	return "", nil
}
