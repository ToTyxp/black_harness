package securityguard

import (
	"maps"
	"slices"
	"strings"

	"bbx-go/contracts/ports/guard"
)

type ShellOptions struct {
	Boundary         string
	Worker, Readonly bool
	Depth            int
	BranchScope      BranchWriteScope
	FrozenGate       bool
	BranchLeadMode   BranchLeadMode
	BranchBaseRef    string
	HeadUncertain    bool
	RPCPolicy        *guard.TurnSandboxPolicy
}

type shellChain struct {
	locations, skipped                        map[string]struct{}
	stack                                     []map[string]struct{}
	sequenceEnd                               int
	direct, directTail, frozen, chainedWrites bool
}

func possibleWrite(s ShellCommand) bool {
	if slices.ContainsFunc(s.Redirects, func(pair [2]string) bool { return strings.Contains(pair[0], ">") }) {
		return true
	}
	if len(s.Words) == 0 {
		return false
	}
	name := s.Words[0]
	return !inSet(sliceReadonlyPrograms, name) || name == "find" || name == "rg" && flagPresent(s.Words[1:], rgExecOptions)
}

func chainSeparator(s string, opts ShellOptions) bool {
	return s == "&&" || s == "" || !opts.Worker && (s == ";" || s == "\n") || opts.FrozenGate && (s == "(" || s == ")")
}

func newShellChain(commands []ShellCommand, cwd string, opts ShellOptions) shellChain {
	c := shellChain{locations: flagSet(cwd), skipped: flagSet(), sequenceEnd: -1, direct: true, directTail: !opts.Worker, frozen: opts.FrozenGate}
	writes := 0
	for i, cmd := range commands {
		if cmd.Separator == ";" || cmd.Separator == "\n" {
			c.sequenceEnd = i
		}
		if possibleWrite(cmd) {
			writes++
		}
	}
	c.chainedWrites = writes > 1
	for i, cmd := range commands {
		if !chainSeparator(cmd.Separator, opts) {
			c.direct = false
			// An earlier OR-list does not invalidate a final AND-list.
			if i > c.sequenceEnd || cmd.Separator != "||" {
				c.directTail = false
			}
		}
	}
	return c
}

// Earlier uncertain cd commands can leave more than one possible directory.
// Check read-only slices first to keep the reported reason deterministic.
func (c shellChain) ordered(paths ProtectedPaths) ([]string, error) {
	names := slices.Sorted(maps.Keys(c.locations))
	if !paths.ProtectSliceWorktrees || len(names) < 2 {
		return names, nil
	}
	var first, rest []string
	for _, path := range names {
		protected, err := paths.TouchesSliceWorktree(path, true)
		if err != nil {
			return nil, err
		}
		if protected {
			first = append(first, path)
		} else {
			rest = append(rest, path)
		}
	}
	return append(first, rest...), nil
}

const unbalanced = "Unbalanced subshell."

func (c *shellChain) advance(index int, cmd ShellCommand, destinations map[string]struct{}) string {
	switch {
	case c.frozen && cmd.Separator == "(":
		if len(cmd.Words) != 0 || len(cmd.Redirects) != 0 {
			return "Expected a standalone subshell."
		}
		c.stack = append(c.stack, maps.Clone(c.locations))
	case c.frozen && cmd.Separator == ")":
		if len(c.stack) == 0 {
			return unbalanced
		}
		last := len(c.stack) - 1
		c.locations, c.stack = c.stack[last], c.stack[:last]
	case cmd.Separator == "&&" && (c.direct || c.directTail && index > c.sequenceEnd):
		if index < c.sequenceEnd {
			maps.Copy(c.skipped, c.locations)
		}
		c.locations = destinations
	default:
		maps.Copy(c.locations, destinations)
		maps.Copy(c.locations, c.skipped)
		clear(c.skipped)
	}
	all := maps.Clone(c.locations)
	maps.Copy(all, c.skipped)
	if len(all) > ShellMaxWorkingDirectories {
		return "Too many possible command working directories."
	}
	return ""
}

func (c shellChain) finish() string {
	if len(c.stack) != 0 {
		return unbalanced
	}
	return ""
}

func addReasons(existing []string, extra ...string) []string {
	for _, reason := range extra {
		if reason != "" && !slices.Contains(existing, reason) {
			existing = append(existing, reason)
		}
	}
	return existing
}

func (check *ShellCheck) include(other ShellCheck) {
	check.Confirm = addReasons(check.Confirm, other.Confirm...)
	if len(check.Confirm) > 0 {
		check.Ask = nil
	} else {
		check.Ask = addReasons(check.Ask, other.Ask...)
	}
}
