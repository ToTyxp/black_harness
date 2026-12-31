package securityguard

import (
	"regexp"
	"strings"
)

type BranchLeadMode = string

type BranchCommand struct {
	Boundary string
	Paths    ProtectedPaths
	Mode     BranchLeadMode
	Scope    BranchWriteScope
	BaseRef  string
	Writes   bool
}

func flagSet(names ...string) map[string]struct{} {
	flags := make(map[string]struct{}, len(names))
	for _, name := range names {
		flags[name] = struct{}{}
	}
	return flags
}

// These package-private tables are shared by the file, Git and shell policies.
var (
	removal               = flagSet("rm", "rmdir")
	writeCommands         = flagSet("rm", "rmdir", "mv", "cp", "chmod", "chown", "chgrp", "mkdir", "mktemp", "touch", "tee", "ln", "unlink", "dd", "truncate", "install", "patch", "ed", "ex")
	sliceReadonlyPrograms = flagSet("ls", "cat", "head", "tail", "wc", "stat", "file", "find", "rg", "grep", "pwd", "echo", "printf", "realpath", "readlink", "test", "[", "true", "false")
	rgExecOptions         = flagSet("--pre", "--pre-glob", "--hostname-bin")
	findOptions           = regexp.MustCompile(`^-[HLPXEsdx]+$`)
	findMutatingActions   = flagSet("-delete", "-fls", "-fprint", "-fprint0", "-fprintf", "-exec", "-execdir", "-ok", "-okdir")
	inPlace               = map[string]*regexp.Regexp{"sed": regexp.MustCompile(`^-[Ealnrsu]*i`), "perl": regexp.MustCompile(`^-[0-9aclnpsuw]*i`)}
	control               = flagSet("&&", "||", "|", ";", "\n", "")
	childWriteFlags       = map[string]map[string]struct{}{
		"cp":     flagSet("-R", "-r", "-f", "-i", "-n", "-p", "-v", "--recursive"),
		"mv":     flagSet("-f", "-i", "-n", "-v"),
		"rm":     flagSet("-r", "-R", "-f", "-i", "-v", "--recursive", "--force"),
		"rmdir":  flagSet("-v"),
		"mkdir":  flagSet("-p", "-v", "--parents"),
		"touch":  flagSet("-a", "-c", "-m", "--no-create"),
		"tee":    flagSet("-a", "-i", "--append", "--ignore-interrupts"),
		"unlink": flagSet(),
	}
	gitRead         = flagSet("status", "diff", "log", "show", "rev-parse", "ls-files", "ls-tree", "cat-file")
	childGitWrites  = flagSet("add", "commit", "restore", "reset", "merge")
	deputyGitDenied = flagSet("merge", "rebase", "cherry-pick", "reset", "pull", "push", "replace", "update-ref")
)

func flagPresent(args []string, flags map[string]struct{}) bool {
	for _, arg := range args {
		name, _, _ := strings.Cut(arg, "=")
		if _, ok := flags[name]; ok {
			return true
		}
	}
	return false
}
