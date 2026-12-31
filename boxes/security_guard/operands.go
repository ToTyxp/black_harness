package securityguard

import (
	"errors"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
)

type transfer struct {
	operands          []string
	targetDir         string
	recursive, direct bool
}

func transferOperands(args []string) transfer {
	var t transfer
	take := func() string {
		if len(args) == 0 {
			return ""
		}
		value := args[0]
		args = args[1:]
		return value
	}
	for len(args) > 0 {
		word := take()
		switch {
		case word == "--":
			t.operands = append(t.operands, args...)
			return t
		case strings.HasPrefix(word, "--"):
			option, value, attached := strings.Cut(word, "=")
			t.direct = t.direct || len(option) >= 5 && strings.HasPrefix("--no-target-directory", option)
			t.recursive = t.recursive || len(option) > 2 && (strings.HasPrefix("--recursive", option) || strings.HasPrefix("--archive", option))
			if len(option) > 2 && strings.HasPrefix("--target-directory", option) {
				if !attached {
					value = take()
				}
				t.targetDir = value
			} else if len(option) >= 4 && strings.HasPrefix("--suffix", option) && !attached {
				take()
			}
		case strings.HasPrefix(word, "-") && word != "-":
			for i, flag := range word[1:] {
				t.direct = t.direct || flag == 'T'
				t.recursive = t.recursive || strings.ContainsRune("arR", flag)
				if flag == 't' || flag == 'S' {
					value := word[i+2:]
					if value == "" {
						value = take()
					}
					if flag == 't' {
						t.targetDir = value
					}
					break
				}
			}
		default:
			t.operands = append(t.operands, word)
		}
	}
	return t
}

func (t *transfer) destination() string {
	if t.targetDir != "" {
		return t.targetDir
	}
	end := len(t.operands) - 1
	target := t.operands[end]
	t.operands = t.operands[:end]
	return target
}

func (t transfer) intoDirectory(destination string) (bool, error) {
	if t.targetDir != "" || t.direct {
		return t.targetDir != "", nil
	}
	return isDirectory(destination, false)
}

var braceGroup = regexp.MustCompile(`^([^{}]*)\{([^{}]+)\}([^{}]*)$`)

func sourceAlternatives(operand, cwd, home string) ([]string, error) {
	if !strings.ContainsAny(operand, "{}") {
		return []string{operand}, nil
	}
	group := braceGroup.FindStringSubmatch(operand)
	if group == nil || !strings.Contains(group[2], ",") || slices.Contains(strings.Split(group[2], ","), "") {
		return nil, errors.New("Cannot verify brace expansion.")
	}
	literal, err := Absolute(operand, cwd, home)
	if err != nil {
		return nil, err
	}
	if matches, _ := filepath.Glob(literal); len(matches) != 0 {
		return nil, errors.New("Ambiguous brace expansion.")
	}
	values := strings.Split(group[2], ",")
	for i, value := range values {
		values[i] = group[1] + value + group[3]
	}
	return values, nil
}

func recursiveSources(operand, cwd string, paths ProtectedPaths) ([]string, error) {
	alternatives, err := sourceAlternatives(operand, cwd, paths.Home)
	if err != nil {
		return nil, err
	}
	var result []string
	for _, word := range alternatives {
		source, err := Absolute(word, cwd, paths.Home)
		if err != nil {
			return nil, err
		}
		if denied, err := paths.Touches(source, TouchOptions{Patterns: true}); err != nil || denied || word == "" || word != operand && strings.HasPrefix(word, "-") {
			return nil, errors.New("Cannot verify copy source.")
		}
		if !hasMagic(word) {
			result = append(result, source)
			continue
		}
		if hasMagic(filepath.Dir(source)) || strings.Contains(word, "[") || strings.Contains(word, "**") {
			return nil, errors.New("Cannot verify copy pattern.")
		}
		matches := globTargets(source)
		if len(matches) == 0 {
			return nil, errors.New("Unmatched copy pattern.")
		}
		for _, match := range matches {
			if denied, err := paths.Touches(match, TouchOptions{}); err != nil || denied || !strings.Contains(word, "/") && strings.HasPrefix(filepath.Base(match), "-") {
				return nil, errors.New("Cannot verify expanded copy source.")
			}
			result = append(result, match)
		}
	}
	return result, nil
}

func copySourcePaths(operand, cwd string, paths ProtectedPaths, recursive bool) ([]string, error) {
	if recursive {
		return recursiveSources(operand, cwd, paths)
	}
	source, err := Absolute(operand, cwd, paths.Home)
	return []string{source}, err
}

func copyTargetDenial(parsed ParsedSegment, paths ProtectedPaths, boundary string, worker bool) (string, error) {
	t := transferOperands(parsed.Args)
	if t.targetDir == "" && len(t.operands) < 2 {
		return "", nil
	}
	check := func(path string) (string, error) {
		if blocked, err := paths.TouchesSliceWorktree(path, true); err != nil || blocked {
			return SliceWorktreeWriteDeny, err
		}
		return pathDenial(path, paths, boundary, worker, true, true, false)
	}
	destinations, err := PathCandidates(t.destination(), parsed.CommandCWD, paths.Home)
	if err != nil {
		return "", err
	}
	for _, dest := range destinations {
		if reason, err := check(dest); reason != "" || err != nil {
			return reason, err
		}
		into, err := t.intoDirectory(dest)
		if err != nil {
			return "", err
		}
		for _, operand := range t.operands {
			sources, err := copySourcePaths(operand, parsed.CommandCWD, paths, t.recursive)
			if err != nil {
				return "", err
			}
			for _, source := range sources {
				for _, target := range transferTargets(source, dest, into, true) {
					if reason, err := check(target); reason != "" || err != nil {
						return reason, err
					}
					if t.recursive {
						directory, err := recursiveCopyDirectory(source)
						if err != nil {
							return "", err
						}
						if directory {
							children, err := copyDescendants(source, target, nil)
							if err != nil {
								return "", err
							}
							for _, child := range children {
								if reason, err := check(child.Path); reason != "" || err != nil {
									return reason, err
								}
							}
						}
					}
				}
			}
		}
	}
	return "", nil
}

var chmodMode = regexp.MustCompile(`^-[rwxXstugo]+$`)

func findDeletionRoots(args []string) []string {
	var roots []string
	for i := 0; i < len(args); i++ {
		word := args[i]
		switch {
		case findOptions.MatchString(word) || word == "--" || len(word) > 2 && (strings.HasPrefix(word, "-O") || strings.HasPrefix(word, "-D")):
			continue
		case word == "-D":
			i++
		case word == "-f":
			i++
			if i < len(args) {
				roots = append(roots, args[i])
			} else {
				roots = append(roots, ".")
			}
		case strings.HasPrefix(word, "-") || word == "!" || word == "(":
			i = len(args)
		default:
			roots = append(roots, word)
		}
	}
	if len(roots) == 0 {
		return []string{"."}
	}
	return roots
}

func directoryMutationOperands(program string, args []string) []string {
	if program == "find" && slices.Contains(args, "-delete") {
		return findDeletionRoots(args)
	}
	if program != "rm" && program != "chmod" && program != "chown" && program != "chgrp" {
		return nil
	}
	var operands []string
	var recursive, reference bool
	for i := 0; i < len(args); i++ {
		word := args[i]
		switch {
		case word == "--":
			operands = append(operands, args[i+1:]...)
			i = len(args)
		case strings.HasPrefix(word, "--"):
			option, _, attached := strings.Cut(word, "=")
			recursive = recursive || option == "--recursive"
			if option == "--reference" && program != "rm" {
				reference = true
				if !attached {
					i++
				}
			}
		case strings.HasPrefix(word, "-") && word != "-":
			recursive = recursive || strings.Contains(word, "R") || program == "rm" && strings.Contains(word, "r")
			if program == "chmod" && chmodMode.MatchString(word) {
				operands = append(operands, word)
			}
		default:
			operands = append(operands, word)
		}
	}
	if !recursive {
		return nil
	}
	if program != "rm" && !reference && len(operands) > 0 {
		return operands[1:]
	}
	return operands
}

func directoryMutations(parsed ParsedSegment, home string) ([][2]string, error) {
	var result [][2]string
	candidates := func(raw string) ([]string, error) { return PathCandidates(raw, parsed.CommandCWD, home) }
	if parsed.Program != "mv" {
		for _, operand := range directoryMutationOperands(parsed.Program, parsed.Args) {
			paths, err := candidates(operand)
			if err != nil {
				return nil, err
			}
			for _, path := range paths {
				result = append(result, [2]string{path, ""})
			}
		}
		return result, nil
	}
	t := transferOperands(parsed.Args)
	if len(t.operands) == 0 {
		return nil, nil
	}
	destinations, err := candidates(t.destination())
	if err != nil {
		return nil, err
	}
	for _, dest := range destinations {
		into, err := t.intoDirectory(dest)
		if err != nil {
			return nil, err
		}
		for _, operand := range t.operands {
			sources, err := candidates(operand)
			if err != nil {
				return nil, err
			}
			for _, source := range sources {
				for _, target := range transferTargets(source, dest, into, false) {
					result = append(result, [2]string{source, target})
				}
			}
		}
	}
	return result, nil
}

func followsFindLinks(arg string) bool {
	return arg == "-follow" || findOptions.MatchString(arg) && strings.ContainsAny(arg, "HL")
}

func directoryMutationDenial(parsed ParsedSegment, paths ProtectedPaths, boundary string, worker, childWT bool, scope BranchWriteScope, chained bool) (string, error) {
	if parsed.Program == "find" && slices.Contains(parsed.Args, "-delete") && slices.Contains(parsed.Args, "-files0-from") {
		return "Cannot verify indirect find deletion roots.", nil
	}
	follows := parsed.Program == "find" && slices.ContainsFunc(parsed.Args, followsFindLinks)
	changes, err := directoryMutations(parsed, paths.Home)
	if err != nil {
		return "", err
	}
	for _, change := range changes {
		reason, err := paths.DirectoryDenial(change[0], boundary, scope, !worker, change[1], follows || change[1] != "" && chained)
		if err != nil {
			return "", err
		}
		if reason != "" {
			if childWT && reason != SliceWorktreeWriteDeny && reason != outsideAllow {
				return branchGlobDeny, nil
			}
			return reason, nil
		}
	}
	return "", nil
}

func gitLocation(word string) bool {
	return strings.HasPrefix(word, "--git-dir=") || strings.HasPrefix(word, "GIT_DIR=")
}

func operandDenial(parsed ParsedSegment, cwd, gitCWD string, paths ProtectedPaths, boundary string, worker, writes, sliceWrite, childWT bool, scope BranchWriteScope, chained bool) (string, error) {
	if sliceWrite {
		if blocked, err := paths.TouchesSliceWorktree(gitCWD, true); blocked || err != nil {
			return SliceWorktreeWriteDeny, err
		}
	}
	if paths.ProtectSliceWorktrees && parsed.Program == "cp" && !childWT {
		reason, err := copyTargetDenial(parsed, paths, boundary, worker)
		if err != nil {
			return "Cannot verify copy targets.", nil
		}
		if reason != "" {
			return reason, nil
		}
	}
	operands, err := parsed.OperandPaths(cwd, gitCWD, paths)
	if err != nil {
		return "", err
	}
	for _, path := range operands {
		if sliceWrite {
			if blocked, err := paths.TouchesSliceWorktree(path, true); blocked || err != nil {
				return SliceWorktreeWriteDeny, err
			}
		}
		admin := parsed.Program == "git" && filepath.Base(path) == ".git" && slices.ContainsFunc(parsed.Segment.Words, gitLocation)
		if reason, err := pathDenial(path, paths, boundary, worker, writes && !admin, !(childWT && parsed.LiteralPathspecs()), false); err != nil || reason != "" {
			return reason, err
		}
	}
	if sliceWrite || paths.Turn != nil {
		return directoryMutationDenial(parsed, paths, boundary, worker, childWT, scope, chained)
	}
	return "", nil
}
