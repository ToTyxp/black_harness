package confirmation_test

import (
	"context"
	"encoding/json"
	"errors"
	"os"
	"testing"
	"time"

	"bbx-go/assembly/confirmation"
	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

func TestConfirmationContract(t *testing.T) {
	var frozen struct {
		Cases []struct {
			Request  worktree.MergeConfirmation
			Message  string
			Approved bool
		}
		Responses     []confirmation.Decision
		Timeout       int
		DialogTimeout int `json:"dialog_timeout"`
	}
	data, err := os.ReadFile("../../tests/fixtures/confirmation.json")
	if err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(data, &frozen); err != nil {
		t.Fatal(err)
	}
	for _, test := range frozen.Cases {
		ask := confirmation.Dialog(func(ctx context.Context, message string, timeout int) (string, error) {
			deadline, ok := ctx.Deadline()
			if message != test.Message || timeout != frozen.DialogTimeout || !ok || time.Until(deadline).Round(time.Second) != time.Duration(frozen.Timeout)*time.Second {
				t.Fatalf("wrong prompt %q, timeout %d, deadline %v", message, timeout, deadline)
			}
			return "approved\n", nil
		})
		if got, err := ask.ConfirmMerge(test.Request); err != nil || got != test.Approved {
			t.Fatal(got, err)
		}
	}
	for i, test := range []struct {
		response string
		err      error
	}{
		{"approved\n", nil}, {"denied", nil}, {"timeout", nil}, {"", nil}, {"approved", errors.New("nonzero exit")},
	} {
		ask := confirmation.Dialog(func(context.Context, string, int) (string, error) { return test.response, test.err })
		if got := ask.ConfirmOperation("fixture"); got != frozen.Responses[i] {
			t.Errorf("case %d got %s, want %s", i, got, frozen.Responses[i])
		}
	}
}

func TestConfirmationUnavailable(t *testing.T) {
	var noHost confirmation.Dialog
	if got := noHost.ConfirmOperation("fixture"); got != confirmation.Unavailable {
		t.Fatal(got)
	}
	ask := confirmation.Dialog(func(context.Context, string, int) (string, error) { return "approved", context.DeadlineExceeded })
	got, err := ask.ConfirmMerge(worktree.MergeConfirmation{Branch: "feat/a"})
	var failure *vocab.BbxError
	if got || !errors.As(err, &failure) || failure.Phase != "merge" || failure.Code != "MERGE_CONFIRMATION_REQUIRED" || failure.Message != "feat/a" || failure.Details["reason"] != "timeout" {
		t.Fatalf("wrong refusal: %v %#v", got, failure)
	}
}
