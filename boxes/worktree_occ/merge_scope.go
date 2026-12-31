package worktree_occ

import (
	"maps"
	"slices"
	"strings"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

func parentScopeOwner(state *State, d *worktree.DelegationLease, previous map[string]any) (*worktree.DelegationLease, error) {
	if d != nil && d.State == "ACTIVE" {
		return d, nil
	}
	key, _ := previous["delegation_id"].(string)
	if key == "" || previous["takeover"] == true {
		return nil, nil
	}
	if d == nil {
		record, err := ReadDelegation(state, key)
		if err != nil {
			return nil, err
		}
		d = &record
	}
	if previous["delegation_generation"] != d.Generation || previous["instance_id"] != d.ChildInstanceID || previous["parent_instance_id"] != d.ParentInstanceID ||
		previous["target_ref"] != vocab.HeadsPrefix+d.ChildBranch || previous["dest_ref"] != vocab.HeadsPrefix+d.ParentBranch {
		return nil, vocab.NewError("merge", "DELEGATION_MISMATCH", previous["target_ref"].(string))
	}
	if d.State != "ABSORBED" || d.MergedOID == nil || *d.MergedOID != previous["main_after"] {
		return nil, vocab.NewError("delegate", "DELEGATION_REVOKED", key)
	}
	return d, nil
}

func runsAt(hot RunsByTarget, target string) []map[string]any {
	if hot == nil {
		return nil
	}
	rows := hot[target]
	list := make([]map[string]any, 0, len(rows))
	for _, id := range slices.Sorted(maps.Keys(rows)) {
		list = append(list, rows[id])
	}
	return list
}

func conflictingSibling(state *State, d, sibling worktree.DelegationLease, hot RunsByTarget) (bool, error) {
	if sibling.State != "ACTIVE" || sibling.DelegationID == d.DelegationID {
		return false, nil
	}
	if sibling.ParentInstanceID != d.ParentInstanceID || sibling.ParentContractVersion != d.ParentContractVersion {
		return true, nil
	}
	witness, err := ScopeConflict(d.WriteScope, sibling.WriteScope)
	if err != nil || witness != "" {
		return witness != "", err
	}
	ref, err := ChildRef(sibling.ChildBranch)
	if err != nil {
		return false, err
	}
	leases, err := OpenFor(state, ref, runsAt(hot, ref))
	for _, row := range leases {
		if row.InstanceID == sibling.ChildInstanceID && row.State == "UNKNOWN" {
			return true, nil
		}
	}
	return false, err
}

func requireParentClear(state *State, dest string, d *worktree.DelegationLease, hot RunsByTarget) error {
	if d == nil {
		return RequireClear(state, dest, "merge", runsAt(hot, dest))
	}
	open, err := OpenFor(state, dest, runsAt(hot, dest))
	if err != nil {
		return err
	}
	if len(open) > 0 {
		return vocab.NewError("merge", "OPEN_LEASES", dest)
	}
	leases, err := ForParent(state, dest)
	if err != nil {
		return err
	}
	for _, sibling := range leases {
		conflict, err := conflictingSibling(state, *d, sibling, hot)
		if err != nil {
			return err
		}
		if conflict {
			return vocab.NewError("merge", "OPEN_LEASES", dest)
		}
	}
	return nil
}

type mergeRequest struct {
	target, verified             string
	cleanup, subbranch, takeover bool
}

func (m mergeRequest) checkDestination(dest string) error {
	if m.subbranch && !strings.HasPrefix(dest, vocab.HeadsPrefix+"feat/") {
		return vocab.NewError("merge", "NOT_A_SUBBRANCH", m.target)
	}
	if !m.subbranch && dest != vocab.MainRef {
		return vocab.NewError("merge", "SUBBRANCH_USE_MERGE_BRANCH", m.target)
	}
	return nil
}

func (m mergeRequest) delegation(repo string, state *State, branch *worktree.BranchInstanceSnapshot, prior map[string]any) (*worktree.DelegationLease, error) {
	var d *worktree.DelegationLease
	if m.takeover {
		lease, err := Lookup(state, m.target)
		if err != nil {
			return nil, err
		}
		if lease == nil || lease.State != "ESCALATED" || lease.TakeoverOID != nil || lease.FrozenDraftSHA == nil || *lease.FrozenDraftSHA != m.verified {
			return nil, vocab.NewError("delegate", "DRAFT_MISMATCH", m.target)
		}
		tip, err := RefOID(repo, DraftRef(*lease))
		if err != nil {
			return nil, err
		}
		if tip != m.verified {
			return nil, vocab.NewError("delegate", "DRAFT_MISMATCH", m.target)
		}
		d = lease
	} else if branch != nil && branch.Contract.DelegationID != nil {
		lease, err := ForChild(state, *branch)
		if err != nil {
			return nil, err
		}
		d = &lease
		if d.State != "ABSORBED" || prior == nil {
			if _, err := RequireActiveBranch(state, m.target, nil, nil); err != nil {
				return nil, err
			}
		}
	}
	if prior != nil {
		if (prior["takeover"] == true) != m.takeover {
			return nil, mergeConflict(m.verified)
		}
		if d != nil && (prior["delegation_id"] != d.DelegationID || prior["delegation_generation"] != d.Generation) {
			return nil, vocab.NewError("merge", "DELEGATION_MISMATCH", m.target)
		}
	}
	return d, nil
}
