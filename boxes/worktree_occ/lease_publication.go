package worktree_occ

import (
	"maps"
	"reflect"
	"slices"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/primitives/pathrules"
	"bbx-go/vocab"
)

// Preserve the original record's truth test. An unexpected nonempty
// journal value must not be erased by casting it to a map.
func hasPendingRecast(raw any) bool {
	v := reflect.ValueOf(raw)
	switch v.Kind() {
	case reflect.Slice, reflect.Array, reflect.String, reflect.Map:
		return v.Len() != 0
	default:
		return v.IsValid() && !v.IsZero()
	}
}

func Publishable(item map[string]any) (bool, error) {
	if leaseText(item["staged_oid"]) == "" {
		return false, nil
	}
	pending, err := PendingRebase(item)
	return err == nil && len(pending) == 0 && !hasPendingRecast(item["pending_recast"]), err
}

func publicationParticipants(pending, prior map[string]any) map[string]bool {
	if len(pending) == 0 {
		return nil
	}
	out := make(map[string]bool)
	for sid := range leaseObject(pending["slice_heads"]) {
		if !leaseHas(prior, sid) {
			out[sid] = true
		}
	}
	return out
}

func frozenReservationsMatch(reservations map[string]worktree.ScopeLease, participants map[string]bool, frozen []any) bool {
	if len(participants) == 0 || len(participants) != len(frozen) || len(reservations) != len(participants) {
		return false
	}
	expected := make(map[string]worktree.ScopeLease)
	for _, raw := range frozen {
		row, err := Projected(leaseObject(raw))
		if err != nil || !participants[row.SliceID] {
			return false
		}
		expected[row.SliceID] = row
	}
	return reflect.DeepEqual(reservations, expected)
}

func publicationAttempt(run, item map[string]any, sid string) (map[string]any, error) {
	if leaseHas(run, "request") && !leaseHas(item, "recovery") {
		return nil, vocab.NewError("lease", "LEASE_REQUIRED", sid)
	}
	attempt := StagedRound(item)
	if leaseText(attempt["lease_id"]) == "" || !leaseFieldEqual(attempt["generation"], item["generation"]) {
		return nil, vocab.NewError("lease", "LEASE_REQUIRED", sid)
	}
	return attempt, nil
}

func reservePublication(state *State, run, item map[string]any, sid string, occupied []pathrules.Scope) (worktree.ScopeLease, pathrules.Scope, error) {
	attempt, err := publicationAttempt(run, item, sid)
	if err != nil {
		return worktree.ScopeLease{}, nil, err
	}
	patterns := leaseScope(leaseObject(leaseObject(attempt["spec"])["scope"])["allowed"])
	target := leaseText(run["target_ref"])
	if _, err := RequireActiveBranch(state, target, run, patterns); err != nil {
		return worktree.ScopeLease{}, nil, err
	}
	compiled, err := CheckScope(patterns, occupied)
	if err != nil {
		return worktree.ScopeLease{}, nil, err
	}
	generation, _ := item["generation"].(int)
	oid := leaseText(item["staged_oid"])
	runID := leaseText(run["run_id"])
	return worktree.ScopeLease{
		LeaseID: leaseText(attempt["lease_id"]), RequestID: runID, Branch: vocab.ShortBranchName(target),
		InstanceID: leaseText(run["instance_id"]), RunID: runID, SliceID: sid, Generation: generation,
		State: worktree.LeaseSubmitted, WriteScope: slices.Clone(patterns), ReadPins: []worktree.ReadPin{},
		AttemptID: leaseText(leaseObject(attempt["budget"])["attempt_id"]), CandidateOID: &oid,
	}, compiled, nil
}

// CheckPublication reserves only the increment beyond an earlier partial
// landing. On replay every reservation must equal its frozen journal record.
func CheckPublication(state *State, run map[string]any) (map[string]worktree.ScopeLease, error) {
	target := leaseText(run["target_ref"])
	if _, err := RequireActiveBranch(state, target, run, nil); err != nil {
		return nil, err
	}
	if err := RequireManualPublication(run); err != nil {
		return nil, err
	}
	pending, err := PendingLanding(run)
	if err != nil {
		return nil, err
	}
	prior := leaseObject(leaseObject(run["partial_landed"])["slice_heads"])
	participants := publicationParticipants(pending, prior)
	frozen := leaseList(run["publication_leases"])
	owned := make([]string, len(frozen))
	for i, raw := range frozen {
		owned[i] = leaseText(leaseObject(raw)["lease_id"])
	}
	occupied, err := OccupiedScopes(state, target, owned)
	if err != nil {
		return nil, err
	}
	items := leaseObject(run["slices"])
	reservations := make(map[string]worktree.ScopeLease)
	for _, sid := range slices.Sorted(maps.Keys(items)) {
		if participants != nil && !participants[sid] || leaseHas(prior, sid) {
			continue
		}
		item := leaseObject(items[sid])
		ok, err := Publishable(item)
		if err != nil {
			return nil, err
		}
		if !ok {
			continue
		}
		lease, scope, err := reservePublication(state, run, item, sid, occupied)
		if err != nil {
			return nil, err
		}
		if leaseHas(item, "recovery") {
			occupied = append(occupied, scope)
		}
		reservations[sid] = lease
	}
	if participants != nil && !frozenReservationsMatch(reservations, participants, frozen) {
		return nil, vocab.NewError("lease", "LEASE_MISMATCH", leaseText(run["run_id"]))
	}
	return reservations, nil
}
