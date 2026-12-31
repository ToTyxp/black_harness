package worktree_occ

import (
	"bytes"
	"maps"
	"slices"

	"bbx-go/boxes/worktree_occ/hooks"
	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/primitives/pathrules"
	"bbx-go/vocab"
)

func delegationDirty(checkout, tip string) ([]string, error) {
	hidden, err := HiddenTracked(checkout)
	if err != nil {
		return nil, err
	}
	return delegationStatus(checkout, tip, hidden)
}

// Unlike the sampled status report, a scope decision needs every untracked
// file and must also account for tracked paths hidden from normal status.
func delegationStatus(checkout, tip string, hidden []string) ([]string, error) {
	raw, err := Output(checkout, "status", "--porcelain=v1", "--no-renames", "--untracked-files=all", "--ignore-submodules=none", "-z")
	if err != nil {
		return nil, err
	}
	paths := make(map[string]struct{})
	for _, path := range hidden {
		paths[path] = struct{}{}
	}
	for _, entry := range bytes.Split(raw, []byte{0}) {
		if len(entry) > 0 {
			paths[string(entry[3:])] = struct{}{}
		}
	}
	current, err := Head(checkout)
	if err != nil {
		return nil, err
	}
	if current != tip {
		return nil, vocab.NewError("delegate", "BRANCH_CAS_FAILED", checkout)
	}
	return slices.Sorted(maps.Keys(paths)), nil
}

func shrinkDenied(message string) error {
	return vocab.NewError("delegate", "SCOPE_SHRINK_DENIED", message)
}

func narrowerScope(proposed, previous []string) (bool, error) {
	inner, err := pathrules.CompileScope(proposed, true)
	if err != nil {
		return false, shrinkDenied(err.Error())
	}
	outer, err := pathrules.CompileScope(previous, true)
	if err != nil {
		return false, shrinkDenied(err.Error())
	}
	ok, err := pathrules.StrictShrink(inner, outer)
	if err != nil {
		return false, shrinkDenied(err.Error())
	}
	return ok, nil
}

func requireWorkerCoverage(state *State, target string, proposed []string) error {
	rows, err := OpenFor(state, target, nil)
	if err != nil {
		return err
	}
	for _, row := range rows {
		ok, err := CoversDelegationScope(row.WriteScope, proposed)
		if err != nil {
			return err
		}
		if !ok {
			return shrinkDenied(target)
		}
	}
	return nil
}

func checkDelegatedFiles(repo, tip string, lease worktree.DelegationLease, proposed, dirty []string) error {
	files, err := DiffPaths(repo, lease.BaseSHA, tip)
	if err != nil {
		return err
	}
	touched, err := Touched(repo, lease.BaseSHA, tip, files)
	if err != nil {
		return err
	}
	allowed := map[string]any{"allowed": proposed, "protected": []string{}}
	for _, path := range slices.Concat(touched, dirty) {
		if err := hooks.CheckPath(path, allowed); err != nil {
			return shrinkDenied(err.Error())
		}
	}
	allowed["protected"] = lease.Protect
	if err := CheckChangedLinks(repo, lease.BaseSHA, tip, allowed); err != nil {
		return shrinkDenied(err.Error())
	}
	return nil
}
