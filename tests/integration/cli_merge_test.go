package integration

import (
	"strings"
	"testing"

	"bbx-go/assembly/cli"
	"bbx-go/assembly/container"
	"bbx-go/assembly/ledger"
	"bbx-go/contracts/cli/grammar"
	"bbx-go/contracts/cli/receipt"
	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/primitives/jsonstrict"
	"bbx-go/vocab"
)

type cliMergedChild struct{ worktree.WorktreeOccPort }

func (cliMergedChild) MergeBranch(_, branch, sha string, _ bool) (worktree.MergeReceipt, error) {
	return worktree.MergeReceipt{
		TargetRef: vocab.BranchRef("refs/heads/" + branch), VerifiedSHA: vocab.CommitOID(sha), InstanceID: "child",
		MergedChild:       &worktree.MergedChildRecord{ParentAfter: "landed", VerifiedSHA: vocab.CommitOID(sha), ChangedFiles: []string{"private"}},
		SliceDispositions: map[string]map[string]string{"r": {"s": "engine_landed"}},
	}, nil
}

func TestCLIMergeBranchProjection(t *testing.T) {
	sha := strings.Repeat("a", 40)
	parsed, err := grammar.Parse([]string{"bbx", "merge-branch", "/repo", "feat/demo", sha})
	if err != nil {
		t.Fatal(err)
	}
	args, err := grammar.DecodeNamespace(parsed)
	if err != nil {
		t.Fatal(err)
	}
	rt := &container.RuntimeContainer{Ledger: ledger.New(t.TempDir()), OCC: cliMergedChild{}}
	data, code, err := cli.HandleMergeBranch(rt, args)
	if err != nil || code != 0 {
		t.Fatalf("merge exit %d %v", code, err)
	}
	for _, profile := range []string{"cli", "mcp"} {
		frame, err := receipt.EncodeCLIReceipt(data, profile, "merge-branch")
		if err != nil {
			t.Fatal(err)
		}
		decoded, err := jsonstrict.Decode(frame)
		if err != nil {
			t.Fatal(err)
		}
		result := decoded.(map[string]any)
		child := result["merged_child"].(map[string]any)
		if result["parent_after"] != "landed" || child["parent_after"] != "landed" || result["verified_sha"] != sha || result["preflight_event_id"] == nil {
			t.Fatalf("identity missing: %s", frame)
		}
		if (result["slice_dispositions"] != nil) != (profile == "cli") || (child["changed_files"] != nil) != (profile == "cli") {
			t.Fatalf("wrong projection: %s", frame)
		}
	}
}
