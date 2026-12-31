package worktree_occ

import (
	"cmp"
	"maps"
	"reflect"
	"slices"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

// Absorb verifies outside all locks and revalidates the exact run before
// publication. A stale snapshot is replaced only when the journal requires it.
func Absorb(repo string, state *State, lease worktree.ScopeLease, claim AbsorbClaim) (map[string]any, error) {
	a := absorption{repo, state, lease, claim, map[string]string{}}
	for {
		snap, receipt, err := a.prepare()
		if err != nil || snap == nil {
			return receipt, err
		}
		again, receipt, err := a.publish(*snap)
		if err != nil || !again {
			return receipt, err
		}
	}
}

func lockAbsorption(state *State, id string) (*Locks, func(), error) {
	locks := state.Locks()
	policy, err := locks.PolicyLock()
	if err != nil {
		return nil, nil, err
	}
	run, err := locks.RunLock(id)
	if err != nil {
		policy()
		return nil, nil, err
	}
	return locks, func() { run(); policy() }, nil
}

func (a absorption) lockGroup(locks *Locks, ids []string) (func(), error) {
	selected := map[string]bool{}
	for _, sid := range ids {
		selected[sid] = true
	}
	for sid := range a.drifted {
		selected[sid] = true
	}
	return lockAbsorbSlices(locks, a.lease.RunID, selected)
}

func (a absorption) claimTarget(run map[string]any) (*absorbSnapshot, map[string]any, error) {
	selected, err := a.claim(run, map[string]bool{a.lease.SliceID: true}, true)
	if err != nil || selected == nil {
		return nil, nil, err
	}
	receipt, err := WaitReceipt(run, *selected)
	return nil, receipt, err
}

func (a absorption) confirmDrifted(run map[string]any) error {
	for _, sid := range slices.Sorted(maps.Keys(a.drifted)) {
		if _, err := RequireOwner(run, absorbSlice(run, sid), a.drifted[sid], "ESCALATED"); err != nil {
			return err
		}
	}
	return nil
}

// AbsorptionJournal has already validated this snapshot's journal ownership.
func hasOtherLanding(run map[string]any) bool {
	return len(absorbMap(run["pending_landing"])) != 0 || len(absorbMap(run["pending_f3_landing"])) != 0
}

func (s *absorbSnapshot) include(name, tip string, protect []string) error {
	if len(s.validated) > 0 && (tip != s.tip || !slices.Equal(protect, s.protect)) {
		return branchMoved(s.run)
	}
	s.tip, s.protect = tip, protect
	s.validated = append(s.validated, name)
	return nil
}

func (a absorption) prepare() (*absorbSnapshot, map[string]any, error) {
	id := a.lease.RunID
	locks, unlock, err := lockAbsorption(a.state, id)
	if err != nil {
		return nil, nil, err
	}
	defer unlock()
	run, err := a.state.Run(id, true)
	if err != nil {
		return nil, nil, err
	}
	return a.prepareLocked(run, locks)
}

func (a absorption) prepareLocked(run map[string]any, locks *Locks) (*absorbSnapshot, map[string]any, error) {
	id, sid := a.lease.RunID, a.lease.SliceID
	if journal, err := AbsorptionJournal(run); err != nil {
		return nil, nil, err
	} else if journal != nil {
		_, release, err := RecoverLanding(a.repo, a.state, run, locks, "")
		if release != nil {
			release()
		}
		return nil, nil, err
	}
	if hasOtherLanding(run) {
		return nil, nil, vocab.NewError("lease", "LANDING_PENDING", id)
	}
	row := absorbMap(absorbSlice(run, sid)["lease"])
	if row["lease_id"] != a.lease.LeaseID {
		return nil, nil, absorbMismatch(sid)
	}
	if _, drift := a.drifted[sid]; row["state"] != "SUBMITTED" && !drift {
		release, err := locks.SliceLock(id, sid, true)
		if err != nil {
			return nil, nil, err
		}
		defer release()
		_, owned, err := ownedLease(a.state, run, sid, a.lease.LeaseID)
		if err != nil {
			return nil, nil, err
		}
		if owned["state"] != "ESCALATED" && owned["state"] != "ABSORBED" {
			return nil, nil, absorbMismatch(sid)
		}
		return a.claimTarget(run)
	}
	var submitted []string
	for _, name := range publicationIDs(run["planned_slices"]) {
		if absorbMap(absorbSlice(run, name)["lease"])["state"] == "SUBMITTED" {
			submitted = append(submitted, name)
		}
	}
	release, err := a.lockGroup(locks, submitted)
	if err != nil {
		return nil, nil, err
	}
	defer release()
	if err := a.confirmDrifted(run); err != nil {
		return nil, nil, err
	}
	snap := &absorbSnapshot{run: run}
	for _, name := range submitted {
		if err := a.includeMember(snap, name); err != nil {
			return nil, nil, err
		}
	}
	if len(snap.validated) == 0 {
		return a.claimTarget(run)
	}
	_, err = NeedsCheckoutUpdate(run["child_wt"].(string), run["target_ref"].(string), snap.tip, snap.tip, false)
	return snap, nil, err
}

func (a absorption) includeMember(snap *absorbSnapshot, name string) error {
	lease := absorbMap(absorbSlice(snap.run, name)["lease"])
	item, row, err := ownedLease(a.state, snap.run, name, lease["lease_id"].(string))
	if err != nil {
		return err
	}
	tip, protect, err := a.validate(snap.run, item, row)
	if err != nil || tip == "" {
		return err
	}
	return snap.include(name, tip, protect)
}

func branchMoved(run map[string]any) error {
	return vocab.NewError("lease", "BRANCH_CAS_FAILED", run["target_ref"].(string))
}

func (a absorption) recheck(s absorbSnapshot, ids []string) (map[string]any, error) {
	run, err := a.state.Run(a.lease.RunID, true)
	if err != nil {
		return nil, err
	}
	if journal, err := AbsorptionJournal(run); err != nil || journal != nil {
		return nil, err
	}
	for _, sid := range ids {
		state := absorbMap(absorbSlice(run, sid)["lease"])["state"]
		if state == "ABSORBED" || state == "ESCALATED" {
			return nil, nil
		}
	}
	if hasOtherLanding(run) || !reflect.DeepEqual(run["partial_landed"], s.run["partial_landed"]) || run["target_ref"] != s.run["target_ref"] || len(absorbMap(run["landed"])) > 0 {
		return nil, absorbMismatch(ids[0])
	}
	if err := a.confirmDrifted(run); err != nil {
		return nil, err
	}
	changed, drifted := false, false
	for _, sid := range ids {
		original := absorbSlice(s.run, sid)
		draft, row, err := ownedLease(a.state, run, sid, absorbMap(original["lease"])["lease_id"].(string))
		if err != nil {
			return nil, err
		}
		if draft["host_released"] == true {
			original = maps.Clone(original)
			original["host_released"] = true
		}
		if !reflect.DeepEqual(draft, original) {
			return nil, absorbMismatch(sid)
		}
		tip, protect, err := a.validate(run, draft, row)
		if err != nil {
			return nil, err
		}
		if tip == "" {
			drifted = true
			continue
		}
		changed = changed || tip != s.tip || !slices.Equal(protect, s.protect)
		if err := importedMatches(a.repo, a.lease.RunID, sid, row); err != nil {
			return nil, err
		}
	}
	if drifted {
		return nil, nil
	}
	if changed {
		return nil, branchMoved(run)
	}
	return run, nil
}

func evaluateAbsorption(repo string, s absorbSnapshot) (BisectOutcome, *groupFailure, error) {
	replayed, conflict, err := replayAbsorption(repo, s)
	if err != nil || len(replayed) == 0 {
		return BisectOutcome{}, conflict, err
	}
	proof := map[string]any{}
	for _, candidate := range replayed {
		proof[candidate.SliceID] = map[string]any{}
	}
	probe := preparedAbsorption(s.run, s.tip, replayed, proof, nil)
	if err := CheckLandingProtection(repo, s.run, probe, s.protect); err != nil {
		return BisectOutcome{}, nil, err
	}
	prior, passed := priorObligations(s.run)
	outcome, err := EvaluateGroup(repo, s.run["base_sha"].(string), s.tip, prior, passed, replayed)
	if err == nil && outcome.Failed != nil {
		reason, _ := outcome.FailedResult["reason"].(string)
		conflict = &groupFailure{outcome.Failed.SliceID, cmp.Or(reason, "VERIFY_NONZERO_EXIT"), outcome.FailedResult, outcome.Attribution}
	}
	return outcome, conflict, err
}

func (a absorption) publish(s absorbSnapshot) (bool, map[string]any, error) {
	outcome, failure, err := evaluateAbsorption(a.repo, s)
	if err != nil {
		return false, nil, err
	}
	return a.publishEvaluated(s, outcome, failure)
}

func (a absorption) publishEvaluated(s absorbSnapshot, outcome BisectOutcome, failure *groupFailure) (bool, map[string]any, error) {
	var ids []string
	for _, member := range outcome.Healthy {
		ids = append(ids, member.SliceID)
	}
	if failure != nil {
		ids = append(ids, failure.sid)
	}
	locks, unlock, err := lockAbsorption(a.state, a.lease.RunID)
	if err != nil {
		return false, nil, err
	}
	defer unlock()
	release, err := a.lockGroup(locks, ids)
	if err != nil {
		return false, nil, err
	}
	defer release()
	current, err := a.recheck(s, ids)
	if err != nil || current == nil {
		return err == nil, nil, err
	}
	receipt, err := a.advance(current, s, outcome, ids, failure)
	return false, receipt, err
}

func (f *groupFailure) record(run map[string]any) map[string]any {
	if f == nil {
		return nil
	}
	row := absorbMap(absorbSlice(run, f.sid)["lease"])
	failure := map[string]any{"slice_id": f.sid, "lease_id": row["lease_id"], "reason": f.reason, "join_verify": nil, "failure_attribution": nil}
	if f.verify != nil {
		failure["join_verify"] = f.verify
	}
	if f.attribution != nil {
		failure["failure_attribution"] = f.attribution
	}
	return failure
}

func (a absorption) advance(run map[string]any, s absorbSnapshot, outcome BisectOutcome, ids []string, failed *groupFailure) (map[string]any, error) {
	failure := failed.record(run)
	var prepared map[string]any
	if len(outcome.Healthy) > 0 {
		prepared = preparedAbsorption(run, s.tip, outcome.Healthy, outcome.GroupResults, failure)
		if err := CheckLandingProtection(a.repo, run, prepared, s.protect); err != nil {
			return nil, err
		}
		if prepared["partial"] == true && len(outcome.VerifiedPriorCommands) > 0 {
			prepared["verified_prior_commands"] = slices.Clone(outcome.VerifiedPriorCommands)
		}
		opts := AdvanceOptions{RequireCheckout: true, Record: func() error {
			if prepared["mode"] == "absorb_group" {
				reserveAbsorbGroup(run, prepared, ids)
			}
			return RecordLanding(a.repo, a.state, run, prepared)
		}}
		for _, candidate := range outcome.Healthy {
			opts.Verify = append(opts.Verify, [2]string{candidate.Ref, candidate.SourceOID})
		}
		if err := Advance(a.repo, run["target_ref"].(string), s.tip, prepared["landed_oid"].(string), opts); err != nil {
			return nil, err
		}
	}
	return a.settlePublished(run, prepared, outcome.Healthy, failure)
}

func (a absorption) settlePublished(run, prepared map[string]any, healthy []GroupCandidate, failure map[string]any) (map[string]any, error) {
	if prepared != nil {
		if err := RestoreGroup(run); err != nil {
			return nil, err
		}
	}
	var rows []map[string]any
	for _, item := range healthy {
		rows = append(rows, absorbMap(absorbSlice(run, item.SliceID)["lease"]))
	}
	return settleAbsorption(a.repo, a.state, run, prepared, rows, failure, a.claim, a.drifted)
}

func reserveAbsorbGroup(run, prepared map[string]any, ids []string) {
	first := absorbSlice(run, ids[0])
	anchor := absorbMap(first["lease"])
	prepared["anchor_lease"] = maps.Clone(anchor)
	reserved := maps.Clone(anchor)
	reserved["state"], reserved["detail"], reserved["pool_instance_id"] = "UNKNOWN", "", "publishing-"+run["run_id"].(string)
	first["lease"] = reserved
	var rows []any
	for _, sid := range ids[1:] {
		item := absorbSlice(run, sid)
		rows = append(rows, item["lease"])
		delete(item, "lease")
	}
	run["publication_leases"] = rows
}
