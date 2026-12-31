package securityguard

import (
	"errors"
	"path/filepath"
	"slices"
	"strings"

	"bbx-go/contracts/primitives/runtimeenv"
	"bbx-go/vocab"
)

var branchGitFlags = map[string]map[string]struct{}{
	"add":     flagSet("-A", "-N", "-f", "-n", "-u", "-v", "--all", "--force", "--dry-run", "--intent-to-add", "--ignore-errors", "--refresh", "--sparse", "--update", "--verbose"),
	"reset":   flagSet("-q", "--quiet", "--hard", "--soft", "--mixed", "--merge", "--keep", "--no-refresh"),
	"restore": flagSet("-S", "-W", "-q", "-s", "--source", "--staged", "--worktree", "--quiet", "--ours", "--theirs", "--ignore-unmerged", "--overlay", "--no-overlay"),
}

func allowedMergeArgs(args []string, base string) bool {
	short := vocab.ShortBranchName(base)
	return slices.Equal(args, []string{short}) || slices.Equal(args, []string{"--no-edit", short}) ||
		slices.Equal(args, []string{short, "--no-edit"}) || slices.Equal(args, []string{"--abort"}) || slices.Equal(args, []string{"--continue"})
}

func gitOperands(sub string, args []string) ([]string, string, error) {
	var operands []string
	var source string
	var separated bool
	before := 0
	for i := 0; i < len(args); i++ {
		word := args[i]
		if !separated && word == "--" {
			separated = true
			before = len(operands)
			continue
		}
		if separated || !strings.HasPrefix(word, "-") {
			operands = append(operands, word)
			continue
		}
		name, value, attached := strings.Cut(word, "=")
		if _, ok := branchGitFlags[sub][name]; !ok || attached && name != "--source" {
			return nil, "", errors.New("Git option is outside the branch write policy.")
		}
		if name == "-s" || name == "--source" {
			if !attached {
				i++
				if i < len(args) {
					value = args[i]
				}
			}
			if value == "" || strings.HasPrefix(value, "-") {
				return nil, "", errors.New("Git restore requires an explicit source tree.")
			}
			source = value
		}
	}
	if sub == "reset" && len(operands) > 0 && (!separated || before > 0) {
		source = operands[0]
		if separated {
			if before != 1 {
				return nil, "", errors.New("Git reset requires a single source tree.")
			}
			operands = operands[1:]
		}
	}
	return operands, source, nil
}

func branchGitPaths(sub string, args []string, base string, literal bool) ([]string, string, error) {
	var operands []string
	var source string
	switch sub {
	case "merge":
		if !allowedMergeArgs(args, base) {
			return nil, "", errors.New("Only merging the frozen base branch or resuming that merge is allowed.")
		}
	case "commit":
		for _, pair := range scanGitArgs(sub, args) {
			switch pair[0] {
			case "--pathspec-from-file", "--interactive", "--patch", "-i", "-p":
				return nil, "", errors.New("Git commit requires inspectable pathspecs.")
			case "":
				operands = append(operands, pair[1])
			}
		}
	default:
		var err error
		operands, source, err = gitOperands(sub, args)
		if err != nil {
			return nil, "", err
		}
	}
	if !literal && slices.ContainsFunc(operands, func(p string) bool { return strings.ContainsAny(p, "[]") }) {
		return nil, "", errors.New("Bracket paths require explicit literal pathspecs. Use git --literal-pathspecs add -- '<path>'.")
	}
	for _, path := range operands {
		if path == "" || strings.HasPrefix(path, ":") || strings.ContainsAny(path, "*?") {
			return nil, "", errors.New("Git requires literal pathspecs for branch writes.")
		}
	}
	return operands, source, nil
}

func gitDiffFlags() []string {
	return []string{"diff", "--name-only", "-z", "--no-ext-diff", "--no-textconv", "--no-renames"}
}

func commitIncludesWorktree(args []string) bool {
	for _, pair := range scanGitArgs("commit", args) {
		if pair[0] == "-a" || pair[0] == "--all" || pair[0] == "--include" {
			return true
		}
	}
	return false
}

// Git resolves the physical cwd before interpreting relative pathspecs.
func changedGitPaths(sub string, args []string, cwd, boundary string, operands []string, source string) ([]string, error) {
	root := runtimeenv.ResolvePath(boundary)
	physical := runtimeenv.ResolvePath(cwd)
	specs := []string{"--"}
	for _, path := range operands {
		target := filepath.Clean(lexicalJoin(physical, path))
		specs = append(specs, relativeTo(target, root))
	}
	probe := gitProbe{dir: boundary}
	diff := gitDiffFlags()
	var commands [][]string
	switch sub {
	case "commit":
		commands = append(commands, append(diff, "--cached", "--"))
		if len(operands) > 0 || commitIncludesWorktree(args) {
			commands = append(commands, append(diff, specs...))
		}
	case "add":
		others := []string{"ls-files", "-z", "--others"}
		if !slices.Contains(args, "-f") && !slices.Contains(args, "--force") {
			others = append(others, "--exclude-standard")
		}
		commands = append(commands, append(diff, specs...), append(others, specs...))
	case "restore":
		if source != "" {
			commands = append(commands, append(append(diff, "--end-of-options", source), specs...), append(append(diff, "--cached", "--end-of-options", source), specs...))
		} else {
			commands = append(commands, append(diff, specs...))
			if slices.Contains(args, "--staged") || slices.Contains(args, "-S") {
				commands = append(commands, append(append(diff, "--cached"), specs...))
			}
		}
	case "reset":
		if slices.Contains(args, "--soft") {
			return nil, nil
		}
		if len(operands) > 0 && !slices.Contains(args, "--") {
			revs, err := (gitProbe{dir: boundary, missingOK: true}).paths("rev-parse", "--verify", "--quiet", "--end-of-options", source+"^{tree}")
			if err != nil {
				return nil, err
			}
			if len(revs) > 0 {
				specs = append([]string{"--"}, specs[2:]...)
			} else {
				source = ""
			}
		}
		if source == "" {
			source = "HEAD"
		}
		rev := append([]string{"--end-of-options", source}, specs...)
		commands = append(commands, append(append(diff, "--cached"), rev...))
		if slices.Contains(args, "--hard") || slices.Contains(args, "--merge") || slices.Contains(args, "--keep") {
			commands = append(commands, append(diff, rev...))
		}
	}
	var changes []string
	for _, cmd := range commands {
		names, err := probe.paths(cmd...)
		if err != nil {
			return changes, err
		}
		changes = append(changes, names...)
	}
	return changes, nil
}
