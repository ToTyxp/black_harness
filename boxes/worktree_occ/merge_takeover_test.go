package worktree_occ

import (
	"os"
	"path/filepath"
	"reflect"
	"testing"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

// Mirrors the frozen Python takeover on an actual linked deputy checkout.
// The draft changes the parent's content, not its review or delegation state.
func TestOCCTakeoverPublishesDraft(t *testing.T) {
	e, repo, state, parent, opts := delegationParent(t)
	opts.Allow = []string{"README.md"}
	opened, err := e.OpenDelegation(repo, opts)
	stateMust(t, err)
	branch := opened["child_branch"].(string)
	wt := opened["child_wt"].(string)
	reviewPortCommit(t, wt, "draft\n")
	draft, err := Head(wt)
	stateMust(t, err)
	frozen, err := e.EscalateDelegation(repo, branch, "handoff", nil)
	stateMust(t, err)
	key := opened["delegation_id"].(string)
	lease, err := ReadDelegation(state, key)
	stateMust(t, err)
	ref, err := RefOID(repo, DraftRef(lease))
	stateMust(t, err)
	if ref != draft || frozen["frozen_draft_sha"] != draft || lease.TakeoverOID != nil {
		t.Fatal("draft not pinned before takeover", frozen)
	}

	receipt, err := Takeover(repo, state, branch, draft)
	stateMust(t, err)
	saved, err := ReadDelegation(state, key)
	stateMust(t, err)
	if saved.State != worktree.DelegationEscalated || saved.Generation != 2 || saved.FrozenDraftSHA == nil || *saved.FrozenDraftSHA != draft ||
		saved.TakeoverOID == nil || *saved.TakeoverOID != draft || saved.MergedOID != nil || saved.Reason != "handoff" || saved.UpdatedTS < lease.UpdatedTS {
		t.Fatalf("wrong durable takeover: %+v", saved)
	}
	expected, err := RecordMap(saved)
	stateMust(t, err)
	expected["ok"] = true
	if !reflect.DeepEqual(receipt, expected) {
		t.Fatalf("takeover reply %#v differs from durable lease %#v", receipt, expected)
	}

	after, err := e.ActiveBranch(repo, opts.Branch)
	stateMust(t, err)
	if after.InstanceID != parent.InstanceID || len(after.MergedChildren) != 1 {
		t.Fatal(after)
	}
	child := after.MergedChildren[0]
	if child.InstanceID != lease.ChildInstanceID || child.ChildRef != vocab.BranchRef(vocab.HeadsPrefix+branch) ||
		string(child.VerifiedSHA) != draft || string(child.ParentBefore) != lease.BaseSHA || string(child.ParentAfter) != draft ||
		!reflect.DeepEqual(child.ChangedFiles, []string{"README.md"}) || len(child.MergeParents) != 0 {
		t.Fatalf("wrong child evidence: %+v", child)
	}
	checkout, err := RegisteredChild(repo, state, string(parent.TargetRef))
	stateMust(t, err)
	tip, err := Head(checkout)
	stateMust(t, err)
	data, err := os.ReadFile(filepath.Join(checkout, "README.md"))
	stateMust(t, err)
	if tip != draft || string(data) != "draft\n" {
		t.Fatal("parent checkout not advanced", tip, string(data))
	}
	_, err = Takeover(repo, state, branch, draft)
	stateRequireCode(t, err, "DRAFT_MISMATCH")
}
