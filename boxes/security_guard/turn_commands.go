package securityguard

import (
	"slices"
	"strings"

	"bbx-go/contracts/ports/guard"
)

type ShellCheck struct {
	Denied, Rule string
	Confirm, Ask []string
}

const (
	rpcEscalation = "guard:rpc.escalation_denied"
	rpcOutside    = "guard:rpc.outside_turn_sandbox"
)

var (
	rpcLocalGit      = flagSet("switch", "checkout", "branch", "bisect", "read-tree", "update-ref", "rm", "mv", "clean", "stash")
	rpcExtraPrograms = flagSet("cd", "jq", "cut", "tr", "sort", "uniq")
	catFileExternal  = flagSet("--filters", "--follow-symlinks")
)

func inSet(set map[string]struct{}, word string) bool {
	_, found := set[word]
	return found
}

func rpcGitDenial(p ParsedSegment, policy *guard.TurnSandboxPolicy) ShellCheck {
	sub := p.GitSubcommand
	writable := policy.AllowGitWrite && (inSet(childGitWrites, sub) || inSet(rpcLocalGit, sub))
	if !inSet(gitRead, sub) && !writable || slices.ContainsFunc(GitOverrides(p.GitOptions), func(o GitOption) bool { return o.Directory() == nil }) ||
		gitExternalOption(p.GitArgs) || sub == "cat-file" && flagPresent(p.GitArgs, catFileExternal) {
		return ShellCheck{Denied: "Git operation is outside this turn.", Rule: "guard:rpc.git_write_denied"}
	}
	if sub == "bisect" && slices.Contains(p.GitArgs, "run") {
		return ShellCheck{Denied: "Cannot approve external bisect commands.", Rule: rpcEscalation}
	}
	return ShellCheck{}
}

func rpcProgramAllowed(p ParsedSegment) bool {
	name := p.Program
	_, writes := childWriteFlags[name]
	return name == "" || name == "git" || name == "jj" || inSet(sliceReadonlyPrograms, name) || writes || inSet(rpcExtraPrograms, name) || p.NestedShell()
}

func rpcArgumentsDenied(p ParsedSegment) bool {
	for _, arg := range p.Args {
		option, _, _ := strings.Cut(arg, "=")
		if strings.HasPrefix(option, "-") && strings.Contains(option, "/") {
			return true
		}
		if p.Program == "file" && strings.HasPrefix(arg, "-") || p.Program == "sort" && (strings.HasPrefix(arg, "--compress") || strings.HasPrefix(arg, "-o")) {
			return true
		}
	}
	switch p.Program {
	case "find":
		return flagPresent(p.Args, findMutatingActions)
	case "rg":
		return flagPresent(p.Args, rgExecOptions)
	case "uniq":
		return len(p.Args) > 1
	case "printf", "test", "[":
		return slices.Contains(p.Args, "-v")
	}
	return false
}

func rpcCommandDenial(p ParsedSegment, policy *guard.TurnSandboxPolicy) ShellCheck {
	if p.Program == "jj" && !policy.AllowJJ {
		return ShellCheck{Denied: "The host OCC manages the workspace. Do not run jj.", Rule: "guard:rpc.jj_denied"}
	}
	if p.Program == "git" {
		if check := rpcGitDenial(p, policy); check.Denied != "" {
			return check
		}
	}
	segment := p.Segment
	if !segment.Literal || segment.Assignments != 0 || !inSet(control, segment.Separator) || !slices.Equal(segment.Words, p.Words) ||
		len(p.Words) > 0 && strings.Contains(p.Words[0], "/") || !rpcProgramAllowed(p) ||
		p.NestedShell() && len(p.Args) != 2 || rpcArgumentsDenied(p) ||
		slices.ContainsFunc(segment.Redirects, func(pair [2]string) bool { return pair[1] == "" || strings.Contains(pair[0], "<<") }) {
		return ShellCheck{Denied: "Command cannot be confined to the turn policy.", Rule: rpcEscalation}
	}
	return ShellCheck{}
}

func removalRoots(paths ProtectedPaths, boundary string) []string {
	if paths.Turn != nil {
		return paths.Turn.WritableRoots
	}
	if boundary == "" {
		boundary = paths.Checkout
	}
	return []string{boundary}
}

func removalDenied(p ParsedSegment, paths ProtectedPaths, boundary string) bool {
	roots := removalRoots(paths, boundary)
	separator := slices.Index(p.Args, "--")
	for i, arg := range p.Args {
		if i <= separator || separator < 0 && strings.HasPrefix(arg, "-") {
			continue
		}
		target, err := Absolute(arg, p.CommandCWD, paths.Home)
		if err != nil || !slices.ContainsFunc(roots, func(root string) bool {
			child, err := StrictChild(target, root)
			return err == nil && child
		}) {
			return true
		}
	}
	return false
}

func workerDenial(p ParsedSegment, paths ProtectedPaths, boundary string, readonly, writes, requiresApproval bool) string {
	if requiresApproval || p.BBX {
		return "This command requires the coordinator or a direct, bound BBX invocation."
	}
	if inSet(removal, p.Program) && removalDenied(p, paths, boundary) {
		return "Removal must target a child of a writable root."
	}
	segment := p.Segment
	if readonly && (!segment.Literal || !inSet(control, segment.Separator) || segment.Assignments != 0 ||
		len(p.Words) > 0 && strings.Contains(p.Words[0], "/") || writes || IsShell(p.Program) && !p.NestedShell() ||
		p.Program == "." || p.Program == "eval" || p.Program == "source" || p.Program == "rg" && flagPresent(p.Args, rgExecOptions)) {
		return "Read-only approvals disallow write operations or unverifiable shell syntax."
	}
	return ""
}
