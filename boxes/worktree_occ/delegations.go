package worktree_occ

import (
	"bytes"
	"slices"
	"strings"
	"unicode"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/primitives/pathrules"
	"bbx-go/vocab"
)

func delegationPatterns(values []string, code string) ([]string, error) {
	patterns, err := pathrules.ScopePatterns(values)
	if err != nil {
		return nil, vocab.NewError("delegate", code, err.Error())
	}
	seen := make(map[string]bool)
	out := make([]string, 0, len(patterns))
	for _, pattern := range patterns {
		if !seen[pattern] {
			out = append(out, pattern)
			seen[pattern] = true
		}
	}
	return out, nil
}

func DraftRef(lease worktree.DelegationLease) string { return "refs/bbx/drafts/" + lease.DelegationID }

func lockValue(raw string) (string, error) {
	if !strings.ContainsAny(raw, "\r\n") {
		if strings.IndexFunc(raw, func(r rune) bool {
			return unicode.IsSpace(r) || r >= 0x1c && r <= 0x1f || strings.ContainsRune("[]'\"", r)
		}) < 0 {
			return raw, nil
		}
		for _, quote := range []string{"\"", "'"} {
			if !strings.Contains(raw, quote) {
				return quote + raw + quote, nil
			}
		}
	}
	return "", vocab.NewError("delegate", "INVALID_LOCK_VALUE", raw)
}

// Touched includes reverted intermediate paths, not only the endpoint diff.
func Touched(repo, base, tip string, files []string) ([]string, error) {
	ok, err := Ancestor(repo, base, tip)
	if err != nil {
		return nil, err
	}
	if !ok {
		return nil, vocab.NewError("delegate", "BRANCH_CAS_FAILED", tip)
	}
	return touchedHistory(repo, base, tip, files)
}

func touchedHistory(repo, base, tip string, files []string) ([]string, error) {
	names, err := Output(repo, "log", "--format=", "--name-only", "--no-renames", "--no-ext-diff", "--ignore-submodules=none", "--diff-merges=separate", "--root", "-z", base+".."+tip, "--")
	if err != nil {
		return nil, err
	}
	return touchedPaths(names, files), nil
}

func touchedPaths(names []byte, files []string) []string {
	out := slices.Clone(files)
	for _, name := range bytes.Split(names, []byte{0}) {
		if len(name) > 0 {
			out = append(out, string(name))
		}
	}
	slices.Sort(out)
	return slices.Compact(out)
}
