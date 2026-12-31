package securityguard

import (
	"bytes"
	"context"
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strings"
	"syscall"
	"time"

	"bbx-go/contracts/primitives/runtimeenv"
	"bbx-go/vocab"
)

var safeMergeFlags = flagSet("--ff-only", "--no-ff", "--ff", "--no-edit", "--commit", "--no-commit", "--stat", "--no-stat",
	"-n", "-q", "--quiet", "-v", "--verbose", "--progress", "--no-progress")

func hasSafeMergeOptions(options []string) bool {
	for _, option := range GitOverrides(options) {
		if dir := option.Directory(); dir == nil || *dir == "" {
			return false
		}
	}
	return true
}

func hasSafeMergeArgs(args []string) bool {
	if len(args) == 1 && (args[0] == "--abort" || args[0] == "--quit") {
		return true
	}
	positionals := 0
	var end, ffOnly, noCommit, noEdit bool
	for i := 0; i < len(args); i++ {
		arg := args[i]
		switch {
		case !end && (arg == "--" || arg == "--end-of-options"):
			end = true
		case !end && strings.HasPrefix(arg, "-"):
			switch {
			case arg == "-m" || arg == "--message":
				i++
				if i == len(args) {
					return false
				}
				noEdit = true
			case strings.HasPrefix(arg, "--message=") || strings.HasPrefix(arg, "-m"):
				noEdit = true
			default:
				if _, ok := safeMergeFlags[arg]; !ok {
					return false
				}
				switch arg {
				case "--ff-only", "--ff", "--no-ff":
					ffOnly = arg == "--ff-only"
				case "--no-commit", "--commit":
					noCommit = arg == "--no-commit"
				case "--no-edit":
					noEdit = true
				}
			}
		default:
			if arg == "" {
				return false
			}
			positionals++
		}
	}
	return positionals == 1 && (ffOnly || noCommit || noEdit)
}

type gitProbe struct {
	dir, objectDirectory      string
	missingOK, allowConflicts bool
	stdin                     []byte
}

// Only fixed verification arguments reach Git. No shell command is executed.
func (probe gitProbe) paths(args ...string) ([]string, error) {
	ctx, cancel := context.WithTimeout(context.Background(), GitMutationProbeTimeoutSeconds*time.Second)
	defer cancel()
	cmd := exec.CommandContext(ctx, "/usr/bin/git", append([]string{"--no-pager", "--literal-pathspecs", "-c", "core.fsmonitor=false"}, args...)...)
	cmd.Dir = probe.dir
	env := runtimeenv.CleanGitEnv(map[string]string{"PATH": "/usr/bin:/bin", "HOME": os.Getenv("HOME"), "TMPDIR": os.Getenv("TMPDIR")})
	env["GIT_NO_LAZY_FETCH"] = "1"
	env["GIT_OPTIONAL_LOCKS"] = "0"
	if probe.objectDirectory != "" {
		env["GIT_OBJECT_DIRECTORY"] = probe.objectDirectory
	}
	for k, v := range env {
		cmd.Env = append(cmd.Env, k+"="+v)
	}
	cmd.Stdin = bytes.NewReader(probe.stdin)
	out, err := cmd.Output()
	if err != nil {
		var exit *exec.ExitError
		if !errors.As(err, &exit) || exit.ExitCode() != 1 || (!probe.missingOK && !probe.allowConflicts) {
			return nil, errors.New("Git write paths cannot be verified.")
		}
		if probe.missingOK {
			return nil, nil
		}
	}
	return strings.FieldsFunc(string(out), func(r rune) bool { return r == 0 }), nil
}

func gitMergeConfigIsSafe(cwd, ref string, continuing, allowDisabledHooks bool, options []string) bool {
	probe := gitProbe{dir: cwd, missingOK: true}
	branch := vocab.ShortBranchName(ref)
	if values, err := probe.paths("config", "--get-all", "branch."+branch+".mergeOptions"); err != nil || len(values) != 0 {
		return false
	}
	for _, option := range GitOptions(options) {
		if option.DisablesHooks() {
			return true
		}
	}
	values, err := probe.paths("config", "--get-all", "core.hooksPath")
	if err != nil || len(values) != 0 {
		return err == nil && allowDisabledHooks && slices.Equal(values, []string{os.DevNull + "\n"})
	}
	return safeLocalMergeHooks(cwd, continuing)
}

func safeLocalMergeHooks(cwd string, continuing bool) bool {
	probe := gitProbe{dir: cwd}
	hooks, err := probe.paths("rev-parse", "--path-format=absolute", "--git-path", "hooks")
	if err != nil || len(hooks) != 1 {
		return false
	}
	names := []string{"pre-merge-commit", "prepare-commit-msg", "commit-msg", "post-merge"}
	if continuing {
		names = append(names, "pre-commit", "post-commit")
	}
	for _, name := range names {
		if syscall.Access(filepath.Join(strings.TrimSuffix(hooks[0], "\n"), name), 1) == nil {
			return false
		}
	}
	return true
}

func changesGitPrefix(word string) bool {
	return strings.Contains(word, "GIT_") || word == "--split-string" || strings.HasPrefix(word, "-S") || strings.HasPrefix(word, "--split-string=")
}

func isSafeFeatureMerge(parsed ParsedSegment, gitCWD string, headUncertain bool) bool {
	segment := parsed.Segment
	if headUncertain || parsed.GitSubcommand != "merge" || !segment.Literal || segment.Assignments != 0 {
		return false
	}
	prefix := segment.Words[:len(segment.Words)-len(parsed.Words)]
	continuing := slices.Equal(parsed.GitArgs, []string{"--continue"})
	if continuing {
		if !slices.Equal(prefix, []string{"env", "GIT_EDITOR=:"}) || parsed.Words[0] != "git" {
			return false
		}
	} else if !hasSafeMergeArgs(parsed.GitArgs) || slices.ContainsFunc(prefix, changesGitPrefix) {
		return false
	}
	if !hasSafeMergeOptions(parsed.GitOptions) {
		return false
	}
	probe := gitProbe{dir: gitCWD}
	refs, err := probe.paths("symbolic-ref", "--quiet", "HEAD")
	if err != nil || len(refs) != 1 {
		return false
	}
	ref := strings.TrimSuffix(refs[0], "\n")
	const feature = vocab.HeadsPrefix + "feat/"
	if !strings.HasPrefix(ref, feature) || len(ref) == len(feature) {
		return false
	}
	inside, err := probe.paths("rev-parse", "--is-inside-work-tree")
	return err == nil && slices.Equal(inside, []string{"true\n"}) && gitMergeConfigIsSafe(gitCWD, ref, continuing, false, parsed.GitOptions)
}
