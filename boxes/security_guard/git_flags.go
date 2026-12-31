package securityguard

import (
	"slices"
	"strings"

	"bbx-go/contracts/policies/guardpolicy"
)

// Competing options are part of the contract for Git's unique prefixes.
// A trailing '=' means that a separate word is consumed unless negated.
const checkoutOptions = "guess quiet recurse-submodules progress merge conflict= detach track force orphan= overwrite-ignore ignore-other-worktrees discard-changes"

type gitFlagSpec struct {
	long            []string
	value, optional string
	destructive     map[string]struct{}
	toggles         map[string]string
}

var gitFlagSpecs = map[string]gitFlagSpec{
	"commit": {
		long: strings.Fields("quiet verbose file= author= date= message= reedit-message= reuse-message= fixup= squash= " +
			"reset-author trailer= signoff template= edit cleanup= status gpg-sign all include interactive " +
			"patch unified= inter-hunk-context= only verify dry-run short branch ahead-behind porcelain " +
			"long null amend post-rewrite untracked-files pathspec-from-file= pathspec-file-nul allow-empty allow-empty-message"),
		value: "mFCctU", optional: "Su",
	},
	"branch": {
		long: strings.Fields("verbose quiet track set-upstream set-upstream-to= unset-upstream color remotes contains " +
			"with abbrev all delete move omit-empty copy list show-current create-reflog " +
			"edit-description force merged column sort= points-at= ignore-case recurse-submodules format="),
		value: "u", optional: "t",
		destructive: flagSet("-D", "-M", "-C", "--delete", "--force", "--move", "--copy"),
		toggles:     map[string]string{"-d": "--delete", "-f": "--force", "-m": "--move", "-c": "--copy"},
	},
	"checkout": {
		long:        strings.Fields(checkoutOptions + " overlay ours theirs patch unified= inter-hunk-context= ignore-skip-worktree-bits pathspec-from-file= pathspec-file-nul"),
		value:       "bBU",
		destructive: flagSet("--force", "-B", "-2", "--ours", "-3", "--theirs", "--discard-changes", "--merge", "--patch", "--pathspec-from-file", "--"),
		toggles:     map[string]string{"-f": "--force", "-m": "--merge", "-p": "--patch"},
	},
	"switch": {
		long: strings.Fields(checkoutOptions + " create= force-create="), value: "cC",
		destructive: flagSet("--force", "--discard-changes", "--force-create"),
		toggles:     map[string]string{"-f": "--force", "-C": "--force-create"},
	},
	"restore": {
		long: strings.Fields("source= staged worktree ignore-unmerged overlay quiet recurse-submodules progress merge " +
			"conflict= ours theirs patch unified= inter-hunk-context= ignore-skip-worktree-bits pathspec-from-file= pathspec-file-nul"),
		value: "sU", toggles: map[string]string{"-S": "--staged", "-W": "--worktree"},
	},
	"clean": {
		long: strings.Fields("quiet dry-run force interactive exclude="), value: "e",
		toggles: map[string]string{"-n": "--dry-run", "-f": "--force"},
	},
	"symbolic-ref": {
		long: strings.Fields("quiet delete short recurse"), value: "m",
		destructive: flagSet("--delete"), toggles: map[string]string{"-d": "--delete"},
	},
}

func gitExternalOption(args []string) bool {
	for _, arg := range args {
		flag, _, _ := strings.Cut(arg, "=")
		if !strings.HasPrefix(flag, "--") || len(flag) <= 2 {
			continue
		}
		for _, name := range []string{"--ext-diff", "--textconv", "--output", "--exec", "--exec-path"} {
			if strings.HasPrefix(name, flag) {
				return true
			}
		}
	}
	return false
}

func (s gitFlagSpec) expandLong(prefix string) string {
	var unique string
	for _, entry := range s.long {
		if strings.TrimSuffix(entry, "=") == prefix {
			return entry
		}
		if strings.HasPrefix(entry, prefix) {
			if unique != "" {
				unique = "-"
			} else {
				unique = entry
			}
		}
	}
	if unique == "-" {
		return ""
	}
	return unique
}

// scanGitArgs keeps option order. The empty flag denotes a positional operand.
func scanGitArgs(sub string, args []string) [][2]string {
	spec := gitFlagSpecs[sub]
	var pairs [][2]string
	take := func() string {
		if len(args) == 0 {
			return ""
		}
		value := args[0]
		args = args[1:]
		return value
	}
	for len(args) != 0 {
		word := take()
		switch {
		case word == "--" || word == "--end-of-options":
			pairs = append(pairs, [2]string{word, ""})
			for _, arg := range args {
				pairs = append(pairs, [2]string{"", arg})
			}
			return pairs
		case strings.HasPrefix(word, "--"):
			option, value, attached := strings.Cut(word, "=")
			name, negated := strings.CutPrefix(option[2:], "no-")
			if entry := spec.expandLong(name); name != "" && entry != "" {
				option = strings.TrimSuffix(option, name) + strings.TrimSuffix(entry, "=")
				if strings.HasSuffix(entry, "=") && !negated && !attached {
					value = take()
				}
			}
			pairs = append(pairs, [2]string{option, value})
		case strings.HasPrefix(word, "-") && word != "-":
			for i, flag := range word[1:] {
				option := "-" + string(flag)
				if strings.ContainsRune(spec.value, flag) {
					value := word[i+2:]
					if value == "" {
						value = take()
					}
					pairs = append(pairs, [2]string{option, value})
					break
				}
				pairs = append(pairs, [2]string{option, ""})
				if strings.ContainsRune(spec.optional, flag) {
					break
				}
			}
		default:
			pairs = append(pairs, [2]string{"", word})
		}
	}
	return pairs
}

func isDestructiveGit(sub string, args []string) bool {
	if slices.Contains(guardpolicy.GetGuardPolicy().HostConfirmation.GitForceAskSubcommands, sub) {
		return true
	}
	if sub == "stash" || sub == "worktree" {
		for _, arg := range args {
			if !strings.HasPrefix(arg, "-") {
				return sub == "stash" && (arg == "drop" || arg == "clear") || sub == "worktree" && (arg == "remove" || arg == "prune")
			}
		}
		return false
	}
	spec, known := gitFlagSpecs[sub]
	if !known {
		return false
	}
	active := map[string]bool{}
	positionals := 0
	newBranch := false
	for _, pair := range scanGitArgs(sub, args) {
		option, value := pair[0], pair[1]
		switch {
		case option == "":
			positionals++
		case sub == "checkout" && option == "-b":
			newBranch = value != "" && !strings.HasPrefix(value, "-")
		case strings.HasPrefix(option, "--no-"):
			delete(active, "--"+option[5:])
		default:
			if alias, ok := spec.toggles[option]; ok {
				option = alias
			}
			active[option] = true
		}
	}
	for flag := range spec.destructive {
		if active[flag] {
			return true
		}
	}
	switch sub {
	case "checkout":
		return !newBranch || positionals > 1
	case "restore":
		return !active["--staged"] || active["--worktree"]
	case "clean":
		return !active["--dry-run"] || active["--force"]
	case "commit":
		return active["--amend"]
	default:
		return sub == "symbolic-ref" && positionals >= 2
	}
}
