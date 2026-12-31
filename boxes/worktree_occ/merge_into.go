package worktree_occ

import (
	"cmp"
	"maps"
	"slices"
	"time"

	"bbx-go/contracts/policies/reviewpolicy"
	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/primitives/sourcemetrics"
	"bbx-go/vocab"
)

func (a mergeAttempt) finished(repo string, state *State, record map[string]any) (mergeDecision, error) {
	j := PendingMerge{a.files.path, a.files.pendingPath, record}
	receipt, err := finishMergeJournal(repo, state, j, a.cleanup)
	return mergeDecision{receipt: receipt}, err
}

func (a mergeAttempt) missingDestination(repo string, state *State) (mergeDecision, error) {
	code := "MAIN_BRANCH_MISSING"
	if a.subbranch {
		code = "BASE_BRANCH_MISSING"
		if a.files.previous != nil {
			main, err := RefOID(repo, vocab.MainRef)
			if err != nil {
				return mergeDecision{}, err
			}
			if main != "" {
				included, err := Ancestor(repo, a.files.previous["main_after"].(string), main)
				if err != nil {
					return mergeDecision{}, err
				}
				if included {
					return a.finished(repo, state, a.files.previous)
				}
			}
		}
	}
	return mergeDecision{}, vocab.NewError("merge", code, a.dest)
}

func (a mergeAttempt) checkedSource(repo string, state *State) (source, checkout string, err error) {
	source = a.target
	if a.takeover {
		source = DraftRef(*a.d)
	}
	tip, err := RefOID(repo, source)
	if err != nil {
		return "", "", err
	}
	if tip != a.verified {
		return "", "", vocab.NewError("merge", "CHILD_SHA_MISMATCH", a.target)
	}
	checkout = repo
	if a.snapshot != nil && !a.takeover {
		checkout, err = CleanChildCheckout(repo, state, a.target, a.verified)
		if err != nil {
			return "", "", err
		}
	}
	if a.snapshot == nil || checkout == "" {
		return "", "", vocab.NewError("merge", "CHILD_WORKTREE_REQUIRED", a.target)
	}
	return source, checkout, nil
}

type publication struct {
	source, current, after string
	advisories             []string
	parentID               string
	child                  worktree.MergedChildRecord
	timing                 worktree.MergeTiming
}

func (a mergeAttempt) mergeInto(repo string, state *State) (mergeDecision, error) {
	var empty mergeDecision
	a.cleanup = a.cleanup || a.files.pending["cleanup"] == true
	record := a.files.record()
	dest, _ := record["dest_ref"].(string)
	if record != nil && cmp.Or(dest, vocab.MainRef) != a.dest {
		return empty, mergeConflict(a.verified)
	}
	if a.snapshot != nil && a.snapshot.MergedVerifiedSHA != nil && string(*a.snapshot.MergedVerifiedSHA) != a.verified {
		return empty, vocab.NewError("merge", "BRANCH_INSTANCE_SEALED", a.target)
	}
	current, err := RefOID(repo, a.dest)
	if err != nil {
		return empty, err
	}
	if current == "" {
		return a.missingDestination(repo, state)
	}
	if record != nil {
		included, err := Ancestor(repo, record["main_after"].(string), current)
		if err != nil {
			return empty, err
		}
		if included {
			return a.finished(repo, state, record)
		}
	}
	if a.files.previous != nil || a.files.pending != nil && a.files.pending["main_before"] != current {
		code := "MAIN_MOVED"
		if a.subbranch {
			code = "BASE_MOVED"
		}
		return empty, vocab.NewError("merge", code, a.verified)
	}
	source, checkout, err := a.checkedSource(repo, state)
	if err != nil {
		return empty, err
	}
	p := publication{source: source, current: current, after: a.verified, advisories: []string{}}
	if a.subbranch {
		parent, err := registeredParent(repo, state, a.snapshot, a.dest)
		if err != nil {
			return empty, err
		}
		q := childGate{Child: *a.snapshot, Parent: parent, Checkout: checkout, Verified: a.verified, Current: current}
		ask, child, timing, err := prepareChild(repo, state, q, a.files.pending, a.gated, a.gateMS, a.d, a.takeover)
		if err != nil || ask != nil {
			return mergeDecision{gate: ask}, err
		}
		p.after, p.parentID, p.child, p.timing = string(child.ParentAfter), parent.InstanceID, child, timing
	} else {
		confirm, err := a.prepareMain(repo, checkout, &p)
		if err != nil || confirm != nil {
			return mergeDecision{confirm: confirm, branch: a.snapshot}, err
		}
	}
	return a.publishMerge(repo, state, p)
}

func mergeHotspots(repo, checkout, current, verified string) ([]string, error) {
	changed, err := DiffPaths(repo, current, verified)
	var baseline map[string]string
	if err == nil {
		baseline, err = BaseSources(repo, current, changed)
	}
	if err != nil {
		return nil, err
	}
	policy := reviewpolicy.GetReviewPolicy().Preflight.HotspotAdvisory
	return sourcemetrics.CollectHotspotAdvisories(checkout, changed, policy.MaxFileLines, policy.MaxFunctionCC, policy.MaxItems, baseline), nil
}

func (a mergeAttempt) prepareMain(repo, checkout string, p *publication) (*worktree.MergeConfirmation, error) {
	fast, err := Ancestor(repo, p.current, a.verified)
	if err != nil {
		return nil, err
	}
	if !fast {
		return nil, vocab.NewError("merge", "NON_FAST_FORWARD", a.verified)
	}
	accepted, err := requireDeliveryReview(repo, *a.snapshot, a.verified, p.current)
	if err != nil {
		return nil, err
	}
	if a.confirmation != nil {
		p.advisories = a.confirmation.HotspotAdvisories
		return nil, nil
	}
	p.advisories, err = mergeHotspots(repo, checkout, p.current, a.verified)
	if err != nil || a.snapshot.Coordinator != "codex" {
		return nil, err
	}
	main, err := CheckoutForUpdate(repo, a.dest, true)
	if err != nil {
		return nil, err
	}
	if _, err := NeedsCheckoutUpdate(main, a.dest, p.current, a.verified, a.files.pending != nil); err != nil {
		return nil, err
	}
	return &worktree.MergeConfirmation{Repo: repo, Branch: vocab.ShortBranchName(a.target), InstanceID: a.snapshot.InstanceID, ContractVersion: a.snapshot.ContractVersion,
		BaseSHA: vocab.CommitOID(p.current), VerifiedSHA: vocab.CommitOID(a.verified), DiffStat: accepted.DiffStat, Cleanup: a.cleanup, HotspotAdvisories: slices.Clone(p.advisories)}, nil
}

func publishedReviews(reviews []worktree.BranchReviewRecord, times map[string]any) ([]any, error) {
	rows := make([]any, 0, len(reviews))
	for _, review := range reviews {
		row, err := RecordMap(review)
		if values, exists := times[review.OutPath].(map[string]any); exists && err == nil {
			var interval map[string]any
			interval, err = ReviewInterval(values)
			maps.Copy(row, interval)
		}
		if err != nil {
			return nil, err
		}
		rows = append(rows, row)
	}
	return rows, nil
}

func (a mergeAttempt) mergeEvidence(repo string, state *State, p publication) (record, history map[string]any, err error) {
	id := a.snapshot.InstanceID
	dispositions, err := mergeDispositions(repo, state, a.runs, id, a.verified)
	if err != nil {
		return nil, nil, err
	}
	times, err := InstanceHistory(state, *a.snapshot)
	if err != nil {
		return nil, nil, err
	}
	record = map[string]any{"target_ref": a.target, "instance_id": id, "main_before": p.current, "main_after": p.after, "verified_sha": a.verified,
		"run_ids": append([]string{}, slices.Sorted(maps.Keys(dispositions))...), "slice_dispositions": dispositions, "dest_ref": a.dest}
	history = map[string]any{"target_ref": a.target, "instance_id": id, "verified_sha": a.verified, "child_wt": ChildPath(state, a.target),
		"created_at": times["created_at"], "base_ref": a.snapshot.Contract.BaseRef, "delegation_id": a.snapshot.Contract.DelegationID, "merged_at": UTCNow()}
	if a.subbranch {
		record["parent_instance_id"] = p.parentID
		record["merged_child"] = p.child
		record["timing"] = p.timing
	} else {
		reviewTimes, _ := times["review_times"].(map[string]any)
		history["reviews"], err = publishedReviews(a.snapshot.Reviews, reviewTimes)
	}
	if a.d != nil {
		record["delegation_id"], record["delegation_generation"], record["takeover"] = a.d.DelegationID, a.d.Generation, a.takeover
	}
	return record, history, err
}

func (a mergeAttempt) prepareMerge(repo string, record, history map[string]any) error {
	if after := record["main_after"].(string); after != a.verified {
		if err := PublishRef(repo, PendingMergeRef(a.files.path), after); err != nil {
			return err
		}
	}
	if err := WriteJSON(historyPath(a.files.path), history); err != nil {
		return err
	}
	pending := maps.Clone(record)
	pending["cleanup"] = a.cleanup
	return WriteJSON(a.files.pendingPath, pending)
}

func (a mergeAttempt) publishMerge(repo string, state *State, p publication) (mergeDecision, error) {
	record, history, err := a.mergeEvidence(repo, state, p)
	if err == nil {
		record, err = RecordMap(record)
	}
	if err == nil {
		history, err = RecordMap(history)
	}
	if err != nil {
		return mergeDecision{}, err
	}
	start := time.Now()
	err = Advance(repo, a.dest, p.current, p.after, AdvanceOptions{
		Verify: [][2]string{{p.source, a.verified}}, Recovering: a.files.pending != nil, RequireCheckout: true,
		Record: func() error { return a.prepareMerge(repo, record, history) },
	})
	if err != nil {
		return mergeDecision{}, err
	}
	if a.subbranch {
		record["timing"].(map[string]any)["cas_checkout_ms"] = int(time.Since(start).Milliseconds())
	}
	result, err := a.finished(repo, state, record)
	if len(p.advisories) > 0 {
		result.receipt.HotspotAdvisories = p.advisories
	}
	return result, err
}
