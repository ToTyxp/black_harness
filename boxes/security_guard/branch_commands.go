package securityguard

import (
	"slices"
	"strings"

	"bbx-go/contracts/ports/guard"
)

const (
	deputyGitDeny       = "Deputies cannot merge, rewrite history or publish Git refs."
	uninspectableBranch = "Branch locks require inspectable shell commands."
	branchProgramDeny   = "Shell program is outside the branch policy."
)

func branchDenial(reason string, scope BranchWriteScope) ShellCheck {
	rule := branchProtect
	if scope.Role == guard.RoleDeputy {
		switch reason {
		case deputyGitDeny:
			rule = "guard:deputy.git_denied"
		case outsideAllow:
			rule = "guard:deputy.outside_allow"
		case branchGlobDeny:
			rule = "guard:deputy.protect"
		}
	}
	return ShellCheck{Denied: reason, Rule: rule}
}

func writesFiles(p ParsedSegment) bool {
	switch p.Program {
	case "git":
		return !inSet(gitRead, p.GitSubcommand) || gitExternalOption(p.GitArgs)
	case "find":
		return flagPresent(p.Args, findMutatingActions)
	case "sort":
		return slices.ContainsFunc(p.Args, func(arg string) bool {
			key, _, _ := strings.Cut(arg, "=")
			return key == "--output" || strings.HasPrefix(arg, "-o")
		})
	}
	if pattern, ok := inPlace[p.Program]; ok {
		return slices.ContainsFunc(p.Args, func(arg string) bool {
			key, _, _ := strings.Cut(arg, "=")
			return key == "--in-place" || pattern.MatchString(arg)
		})
	}
	return inSet(writeCommands, p.Program)
}

func sliceReadonly(p ParsedSegment, writes, safeGitOptions bool) bool {
	if p.Program != "git" {
		return inSet(sliceReadonlyPrograms, p.Program) && !writes && !(p.Program == "rg" && flagPresent(p.Args, rgExecOptions))
	}
	if !safeGitOptions || gitExternalOption(p.GitArgs) {
		return false
	}
	if p.GitSubcommand == "clean" {
		if isDestructiveGit("clean", p.GitArgs) {
			return false
		}
		for _, pair := range scanGitArgs("clean", p.GitArgs) {
			switch pair[0] {
			case "-f", "--force", "-i", "--interactive":
				return false
			}
		}
		return true
	}
	return inSet(gitRead, p.GitSubcommand)
}

func unsafeFileFlag(arg string) bool {
	if strings.HasPrefix(arg, "--") {
		return len(arg) > 2 && slices.ContainsFunc([]string{"--compile", "--decompress", "--uncompress", "--uncompress-noreport"}, func(name string) bool { return strings.HasPrefix(name, arg) })
	}
	return strings.HasPrefix(arg, "-") && strings.ContainsAny(arg, "CzZ")
}

func branchReadDenial(p ParsedSegment, writes bool) string {
	if writes || p.Program == "rg" && flagPresent(p.Args, rgExecOptions) || p.Program == "file" && slices.ContainsFunc(p.Args, unsafeFileFlag) ||
		(p.Program == "printf" || p.Program == "test" || p.Program == "[") && slices.Contains(p.Args, "-v") {
		return branchProgramDeny
	}
	return ""
}

func frozenEnvironment(prefix []string, p ParsedSegment, frozen bool) bool {
	if !frozen || p.Program == "" {
		return false
	}
	if prefix[0] == "env" {
		prefix = prefix[1:]
	}
	for _, word := range prefix {
		if !assignment.MatchString(word) || strings.HasPrefix(word, "GIT_") || strings.HasPrefix(word, "CDPATH=") || strings.HasPrefix(word, "PATH=") {
			return false
		}
	}
	return len(prefix) > 0
}

func branchBuiltin(name string) bool {
	return inSet(sliceReadonlyPrograms, name) || IsShell(name) || inSet(writeCommands, name) || name == "git" || name == "cd" || name == "." || name == "eval" || name == "source"
}

// The second result delegates known file and Git commands to their owning rules.
// A frozen gate expands only the set of runners, never their write permissions.
func branchProgramCheck(p ParsedSegment, ctx BranchCommand, frozen bool) (reason string, needsHandler bool) {
	if ctx.Scope.Role == guard.RoleDeputy && inSet(deputyGitDenied, p.GitSubcommand) {
		return deputyGitDeny, false
	}
	segment := p.Segment
	grouping := frozen && (segment.Separator == "(" || segment.Separator == ")")
	if !segment.Literal || !grouping && !inSet(control, segment.Separator) {
		return uninspectableBranch, false
	}
	prefix := segment.Words[:len(segment.Words)-len(p.Words)]
	if len(prefix) > 0 && !frozenEnvironment(prefix, p, frozen) {
		return uninspectableBranch, false
	}
	if frozen && p.Program != "" && !p.BBX && !ctx.Writes && (!branchBuiltin(p.Program) || p.NestedShell() && len(p.Args) == 2) {
		return "", false
	}
	if len(p.Words) > 0 && p.Words[0] != p.Program {
		return uninspectableBranch, false
	}
	if ctx.Mode == "repo_readonly" && len(segment.Redirects) > 0 {
		return "The repository is read-only for the branch lock.", false
	}
	if inSet(sliceReadonlyPrograms, p.Program) {
		return branchReadDenial(p, ctx.Writes), false
	}
	if _, ok := childWriteFlags[p.Program]; ok || p.Program == "git" {
		return "", true
	}
	if p.Program != "" && !(ctx.Mode == "child_wt" && p.Program == "cd") {
		return branchProgramDeny, false
	}
	return "", false
}

func branchSequenceDenial(commands []ShellCommand, scope BranchWriteScope) ShellCheck {
	scoped := len(scope.Protect)+len(scope.Allowed)+len(scope.Reserved) > 0
	writes := 0
	var checked, other bool
	for _, segment := range commands {
		words, _ := VisibleExecution(segment)
		if len(words) > 0 {
			if words[0] == "git" {
				sub, _, _ := GitInvocation(words[1:])
				if scope.Role == guard.RoleDeputy && inSet(deputyGitDenied, sub) {
					return branchDenial(deputyGitDeny, scope)
				}
				if inSet(childGitWrites, sub) {
					writes++
				}
				checked = checked || sub == "merge" || scoped && (sub == "restore" || sub == "reset")
			}
			_, fileWrite := childWriteFlags[words[0]]
			other = other || fileWrite
		}
		other = other || slices.ContainsFunc(segment.Redirects, func(redir [2]string) bool { return strings.Contains(redir[0], ">") })
	}
	if checked && (writes > 1 || other) {
		return ShellCheck{Denied: "Git merge, restore, and reset require a separate write command to check branch protection."}
	}
	return ShellCheck{}
}
