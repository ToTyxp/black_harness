package integration

import (
	"context"
	"errors"
	"strings"
	"testing"

	"bbx-go/assembly/confirmation"
	"bbx-go/contracts/cli/mcp"
	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

func TestMCPMergeDecision(t *testing.T) {
	sha := strings.Repeat("f", 40)
	argv, _, err := mcp.ArgsToCLI("merge-main", map[string]any{"repo": "/repo", "branch": "feat/demo", "verified_sha": sha}, nil)
	if err != nil {
		t.Fatal(err)
	}
	request := worktree.MergeConfirmation{Repo: argv[2], Branch: argv[3], VerifiedSHA: vocab.CommitOID(argv[4])}
	ask := confirmation.Dialog(func(_ context.Context, message string, _ int) (string, error) {
		if !strings.Contains(message, sha) || !strings.Contains(message, "feat/demo") {
			t.Fatalf("missing identity: %s", message)
		}
		return "denied", nil
	})
	ok, err := ask.ConfirmMerge(request)
	var failure *vocab.BbxError
	if ok || !errors.As(err, &failure) || failure.Details["reason"] != "denied" {
		t.Fatalf("unexpected decision: %v %#v", ok, failure)
	}
}
