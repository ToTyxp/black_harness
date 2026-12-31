package worktree_occ

import (
	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
	"slices"
)

// PublicationProtection keeps a submitted batch bound to the original contract.
func PublicationProtection(run map[string]any, snapshot worktree.BranchInstanceSnapshot) ([]string, error) {
	if _, submitted := run["request"]; submitted && run["contract_version"] != snapshot.ContractVersion {
		return nil, vocab.NewError("lease", "BRANCH_CONTRACT_CHANGED", run["run_id"].(string))
	}
	return slices.Clone(snapshot.Contract.Protect), nil
}

func RequireLandingAncestor(repo, older, current string) error {
	ok, err := Ancestor(repo, older, current)
	if err == nil && !ok {
		return vocab.NewError("land", "BATCH_CONFLICT", "Target no longer contains the batch base or prior landing")
	}
	return err
}

func PreparedRef(run map[string]any) string {
	return RefRoot + "/prepared/" + run["run_id"].(string)
}

func PreparedOID(run map[string]any) string {
	if oid, _ := run["prepared_oid"].(string); oid != "" {
		return oid
	}
	last, _ := run["landed"].(map[string]any)
	if len(last) == 0 {
		last, _ = run["partial_landed"].(map[string]any)
	}
	oid, _ := last["landed_oid"].(string)
	return oid
}

func clearPrepared(repo string, run map[string]any) error {
	ref, oid := PreparedRef(run), PreparedOID(run)
	if oid == "" {
		return nil
	}
	actual, err := RefOID(repo, ref)
	if err == nil && actual == oid {
		_, err = Git(repo, "update-ref", "--no-deref", "-d", ref, oid)
	}
	return err
}

// RecordLanding persists the journal before publishing the prepared ref.
// Lease and manual batch journals have distinct owners during recovery.
func RecordLanding(repo string, state *State, run, prepared map[string]any) error {
	pending, err := PendingLanding(run)
	if err != nil {
		return err
	}
	if pending != nil {
		return vocab.NewError("lease", "LANDING_PENDING", run["run_id"].(string))
	}
	if err := clearPrepared(repo, run); err != nil {
		return err
	}
	if _, leased := prepared["lease_id"]; leased {
		run["pending_landing"] = prepared
	} else {
		run["pending_f3_landing"] = prepared
	}
	run["prepared_oid"] = prepared["landed_oid"]
	if _, err := SaveRun(state, run); err != nil {
		return err
	}
	return PublishRef(repo, PreparedRef(run), prepared["landed_oid"].(string))
}

func settleJournal(state *State, run map[string]any) error {
	run["pending_landing"], run["pending_f3_landing"] = nil, nil
	delete(run, "prepared_oid")
	delete(run, "publication_leases")
	_, err := SaveRun(state, run)
	return err
}

func finishLanding(repo string, state *State, run, prepared map[string]any) error {
	if prepared["partial"] == true {
		run["partial_landed"] = prepared
	} else {
		run["landed"], run["partial_landed"] = prepared, nil
	}
	if err := settleJournal(state, run); err != nil {
		return err
	}
	return clearPrepared(repo, run)
}
