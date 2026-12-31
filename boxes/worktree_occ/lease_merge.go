package worktree_occ

import (
	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

func SaveDelegation(state *State, lease worktree.DelegationLease) error {
	path, err := DelegationPath(state, lease.DelegationID, true)
	if err != nil {
		return err
	}
	data, err := RecordMap(lease)
	if err != nil {
		return err
	}
	// Python tuple defaults are empty arrays. Nil Go slices must not turn
	// into null in the durable record.
	for _, field := range []string{"read_pins", "protect", "dirty_paths"} {
		if data[field] == nil {
			data[field] = []any{}
		}
	}
	return WriteJSON(path, data)
}

func mergeMatchesDelegation(record map[string]any, lease worktree.DelegationLease) bool {
	return record["delegation_generation"] == lease.Generation &&
		record["instance_id"] == lease.ChildInstanceID &&
		record["parent_instance_id"] == lease.ParentInstanceID
}

func sameOID(existing *string, oid string) bool {
	return existing != nil && *existing == oid
}

// FinishMerge is idempotent across a successful CAS and its journal replay.
// A takeover records the draft result without changing delegation state.
func FinishMerge(state *State, record map[string]any) error {
	key := leaseText(record["delegation_id"])
	lease, err := ReadDelegation(state, key)
	if err != nil {
		return err
	}
	if !mergeMatchesDelegation(record, lease) {
		return vocab.NewError("delegate", "DELEGATION_MISMATCH", key)
	}
	oid, ok := record["main_after"].(string)
	if !ok || oid == "" {
		return vocab.NewError("state", "BAD_STATE_RECORD", "main_after")
	}
	if record["takeover"] == true {
		if lease.State != worktree.DelegationEscalated || !sameOID(lease.FrozenDraftSHA, leaseText(record["verified_sha"])) || lease.TakeoverOID != nil && !sameOID(lease.TakeoverOID, oid) {
			return vocab.NewError("delegate", "DRAFT_MISMATCH", key)
		}
		if sameOID(lease.TakeoverOID, oid) {
			return nil
		}
		lease.TakeoverOID = &oid
	} else {
		if lease.State != worktree.DelegationActive && lease.State != worktree.DelegationAbsorbed || lease.MergedOID != nil && !sameOID(lease.MergedOID, oid) {
			return vocab.NewError("delegate", "DELEGATION_REVOKED", key)
		}
		if lease.State == worktree.DelegationAbsorbed && sameOID(lease.MergedOID, oid) {
			return nil
		}
		lease.State = worktree.DelegationAbsorbed
		lease.MergedOID = &oid
	}
	lease.UpdatedTS = leaseTime()
	return SaveDelegation(state, lease)
}
