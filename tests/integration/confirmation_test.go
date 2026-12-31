package integration

import (
	"context"
	"encoding/json"
	"errors"
	"os"
	"slices"
	"strings"
	"testing"
	"time"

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

// These fixture-only requests stop at the public dialog boundary. There is
// neither a native process nor a repository capable of applying a decision.
func TestMergeDialogBinding(t *testing.T) {
	var fixture struct {
		Baseline      string
		Timeout       int
		DialogTimeout int `json:"dialog_timeout"`
		Cases         []struct {
			Request worktree.MergeConfirmation
			Message string
		}
	}
	raw, err := os.ReadFile("../fixtures/confirmation.json")
	if err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(raw, &fixture); err != nil {
		t.Fatal(err)
	}
	if fixture.Baseline != "34b70c13aa33e8052f001f2d97695b91aea87f88" || len(fixture.Cases) != 2 {
		t.Fatal("wrong confirmation baseline")
	}
	for _, sample := range fixture.Cases {
		req := sample.Request
		input := map[string]any{"repo": req.Repo, "branch": req.Branch, "verified_sha": string(req.VerifiedSHA), "cleanup": req.Cleanup}
		args, stdin, err := mcp.ArgsToCLI("merge-main", input, nil)
		want := []string{"merge-main"}
		if req.Cleanup {
			want = append(want, "--cleanup")
		}
		want = append(want, "--", req.Repo, req.Branch, string(req.VerifiedSHA))
		if err != nil || stdin != nil || !slices.Equal(args, want) {
			t.Fatalf("merge argv %q, stdin %v, error %v", args, stdin, err)
		}
		for _, tc := range []struct {
			answer  string
			failure error
			reason  string
		}{
			{"approved", nil, ""},
			{"denied", nil, "denied"},
			{"timeout", nil, "timeout"},
			{"unavailable", nil, "unavailable"},
			{"approved", context.Canceled, "unavailable"},
			{"确认执行", nil, "unavailable"},
		} {
			calls := 0
			start := time.Now()
			timeout := time.Duration(fixture.Timeout) * time.Second
			dialog := confirmation.Dialog(func(ctx context.Context, message string, seconds int) (string, error) {
				calls++
				deadline, ok := ctx.Deadline()
				if !ok || ctx.Err() != nil || deadline.Before(start.Add(timeout)) || deadline.After(time.Now().Add(timeout)) {
					t.Errorf("dialog deadline %v, expected timeout %v", deadline, timeout)
				}
				if seconds != fixture.DialogTimeout || message != sample.Message {
					t.Errorf("dialog identity changed: timeout %d, deadline %v, message %q", seconds, deadline, message)
				}
				return tc.answer, tc.failure
			})
			approved, err := dialog.ConfirmMerge(req)
			var rejected *vocab.BbxError
			if calls != 1 || approved != (tc.reason == "") || approved && err != nil {
				t.Fatalf("reply %q/%v: calls=%d approved=%t err=%#v", tc.answer, tc.failure, calls, approved, err)
			}
			if !approved && (!errors.As(err, &rejected) || rejected.Code != "MERGE_CONFIRMATION_REQUIRED" || rejected.Details["reason"] != tc.reason) {
				t.Errorf("expected refusal %q, got %#v", tc.reason, err)
			}
		}
	}
}
