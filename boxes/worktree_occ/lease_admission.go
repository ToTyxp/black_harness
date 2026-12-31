package worktree_occ

import (
	"slices"

	"bbx-go/contracts/primitives/pathrules"
	"bbx-go/vocab"
)

func WorkerScopes(state *State, target string) ([][]string, error) {
	leases, err := OpenFor(state, target, nil)
	if err != nil {
		return nil, err
	}
	scopes := make([][]string, len(leases))
	for i, lease := range leases {
		if _, err := compileLeaseScope(lease.WriteScope); err != nil {
			return nil, err
		}
		scopes[i] = lease.WriteScope
	}
	return scopes, nil
}

// OccupiedScopes never combines wildcard budgets. An exclusion identifies a
// worker ticket only; the target's delegation reservations remain authoritative.
func OccupiedScopes(state *State, target string, exclude []string) ([]pathrules.Scope, error) {
	leases, err := OpenFor(state, target, nil)
	if err != nil {
		return nil, err
	}
	workers := make([][]string, 0, len(leases))
	for _, lease := range leases {
		if slices.Contains(exclude, lease.LeaseID) {
			continue
		}
		workers = append(workers, lease.WriteScope)
	}
	occupied, err := appendOccupied(nil, workers)
	if err != nil {
		return nil, err
	}
	active, err := ActiveScopes(state, target)
	if err != nil {
		return nil, err
	}
	return appendOccupied(occupied, active)
}

func appendOccupied(occupied []pathrules.Scope, patterns [][]string) ([]pathrules.Scope, error) {
	for _, scope := range patterns {
		compiled, err := compileLeaseScope(scope)
		if err != nil {
			return nil, err
		}
		occupied = append(occupied, compiled)
	}
	return occupied, nil
}

func RequireClear(state *State, target, phase string, runs []map[string]any) error {
	open, err := OpenFor(state, target, runs)
	if err != nil {
		return err
	}
	if len(open) == 0 {
		active, err := ActiveScopes(state, target)
		if err != nil {
			return err
		}
		if len(active) == 0 {
			return nil
		}
	}
	return vocab.NewError(phase, "OPEN_LEASES", target)
}

func RequireAvailable(state *State, run map[string]any, scope []string, exclude string) error {
	target := leaseText(run["target_ref"])
	if _, err := RequireActiveBranch(state, target, run, scope); err != nil {
		return err
	}
	occupied, err := OccupiedScopes(state, target, []string{exclude})
	if err != nil {
		return err
	}
	_, err = CheckScope(scope, occupied)
	return err
}
