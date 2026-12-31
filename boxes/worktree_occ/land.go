package worktree_occ

import (
	"errors"
	"maps"
	"reflect"
	"slices"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

// The original protocol permits three observations when the run or branch
// changes while verification is outside the policy lock.
const landingObservations = 3

type landingPlan struct {
	run             map[string]any
	target, current string
	version         int
	protect         []string
}

func landingLocks(state *State, id string) (func(), error) {
	l := state.Locks()
	p, err := l.PolicyLock()
	if err != nil {
		return nil, err
	}
	r, err := l.RunLock(id)
	if err != nil {
		p()
		return nil, err
	}
	return func() { r(); p() }, nil
}

func (p *landingPlan) inspect(repo string, state *State, id string) (map[string]any, error) {
	release, err := landingLocks(state, id)
	if err != nil {
		return nil, err
	}
	defer release()
	run, err := state.Run(id, true)
	if err != nil {
		return nil, err
	}
	p.run = run
	p.target = run["target_ref"].(string)
	if _, err := RequireActiveBranch(state, p.target, run, nil); err != nil {
		return nil, err
	}
	if err := RequireManualPublication(run); err != nil {
		return nil, err
	}
	if result, ok := run["landed"].(map[string]any); ok {
		return result, clearPrepared(repo, run)
	}
	if run["merged_verified_sha"] != nil {
		return nil, vocab.NewError("land", "RUN_CLOSED", id)
	}
	snap, err := CheckInstance(state, p.target, run["instance_id"].(string))
	if err != nil {
		return nil, err
	}
	p.version = snap.ContractVersion
	if landed, err := recoverBatch(repo, state, run); err != nil || landed != nil {
		return landed, err
	}
	if _, err := CheckPublication(state, run); err != nil {
		return nil, err
	}
	p.protect, err = PublicationProtection(run, snap)
	if err != nil {
		return nil, err
	}
	p.current, err = RefOID(repo, p.target)
	if err == nil && p.current == "" {
		return nil, vocab.NewError("land", "TARGET_BRANCH_MISSING", p.target)
	}
	return nil, err
}

func recoverBatch(repo string, state *State, run map[string]any) (map[string]any, error) {
	pending, err := PendingLanding(run)
	if err != nil || pending == nil {
		return nil, err
	}
	if _, err := CheckPublication(state, run); err != nil {
		return nil, err
	}
	ok, err := ReconcileLanding(repo, state, run)
	if err != nil || !ok {
		return nil, err
	}
	return pending, finishLanding(repo, state, run, pending)
}

func landingReservations(leases map[string]worktree.ScopeLease, heads map[string]any) ([]any, error) {
	rows := []any{}
	for _, sid := range slices.Sorted(maps.Keys(leases)) {
		if _, ok := heads[sid]; ok {
			record, err := RecordMap(leases[sid])
			if err != nil {
				return nil, err
			}
			rows = append(rows, record)
		}
	}
	return rows, nil
}

func (p landingPlan) publish(repo string, state *State, id string, prepared map[string]any) (bool, error) {
	release, err := landingLocks(state, id)
	if err != nil {
		return false, err
	}
	defer release()
	current, err := state.Run(id, true)
	if err != nil || !reflect.DeepEqual(current, p.run) {
		return false, err
	}
	leases, err := CheckPublication(state, p.run)
	if err != nil {
		return false, err
	}
	latest, err := CheckInstance(state, p.target, p.run["instance_id"].(string))
	if err != nil || latest.ContractVersion != p.version || !slices.Equal(latest.Contract.Protect, p.protect) {
		return false, err
	}
	tip, err := RefOID(repo, p.target)
	if err != nil {
		return false, err
	}
	if tip != p.current {
		return false, vocab.NewError("land", "BRANCH_CAS_FAILED", p.target)
	}
	oid, _ := prepared["landed_oid"].(string)
	if oid == "" {
		return true, clearPrepared(repo, p.run)
	}
	return p.advance(repo, state, prepared, leases, oid)
}

func (p landingPlan) advance(repo string, state *State, prepared map[string]any, leases map[string]worktree.ScopeLease, oid string) (bool, error) {
	rows, err := landingReservations(leases, prepared["slice_heads"].(map[string]any))
	if err != nil {
		return false, err
	}
	options := AdvanceOptions{Record: func() error {
		p.run["publication_leases"] = rows
		return RecordLanding(repo, state, p.run, prepared)
	}}
	for _, raw := range prepared["staged_checks"].([]any) {
		pair := raw.([]any)
		options.Verify = append(options.Verify, [2]string{pair[0].(string), pair[1].(string)})
	}
	if err := Advance(repo, p.target, p.current, oid, options); err != nil {
		return false, err
	}
	return true, finishLanding(repo, state, p.run, prepared)
}

func movedDuringPublication(repo string, p landingPlan, err error) (bool, error) {
	var b *vocab.BbxError
	if !errors.As(err, &b) || b.Code != "BRANCH_CAS_FAILED" {
		return false, err
	}
	tip, readErr := RefOID(repo, p.target)
	if readErr != nil {
		return false, readErr
	}
	if tip == p.current {
		return false, err
	}
	return true, nil
}

// Land verifies the proposed tree without holding state or Git locks.
func Land(repo string, state *State, runID string, handoff bool) (map[string]any, error) {
	checks := landingChecks{verify: VerifyMany, memo: map[landingCheck]map[string]any{}}
	return landBatch(repo, state, runID, handoff, checks.prepare)
}

type prepareLanding func(repo string, run map[string]any, current string, handoff bool) (map[string]any, error)

func landBatch(repo string, state *State, runID string, handoff bool, prepare prepareLanding) (map[string]any, error) {
	var plan landingPlan
	for range landingObservations {
		result, err := plan.inspect(repo, state, runID)
		if err != nil || result != nil {
			return result, err
		}
		prepared, err := prepare(repo, plan.run, plan.current, handoff)
		if err != nil {
			return nil, err
		}
		if err := CheckLandingProtection(repo, plan.run, prepared, plan.protect); err != nil {
			return nil, err
		}
		done, err := plan.publish(repo, state, runID, prepared)
		if err != nil {
			if retry, cause := movedDuringPublication(repo, plan, err); !retry {
				return nil, cause
			}
		} else if done {
			return RecordMap(prepared)
		}
	}
	return nil, vocab.NewError("land", "BRANCH_CAS_FAILED", plan.target)
}
