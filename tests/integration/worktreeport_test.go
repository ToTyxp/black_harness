package integration

import (
	"encoding/json"
	"errors"
	"os"
	"testing"

	"bbx-go/contracts/ports/worktree"
	"bbx-go/vocab"
)

func TestWorktreeReceiptRejection(t *testing.T) {
	data, err := os.ReadFile("../fixtures/worktreeport.json")
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Cases []struct{ Receipt worktree.SubmitResult }
	}
	if err := json.Unmarshal(data, &fixture); err != nil {
		t.Fatal(err)
	}
	r := fixture.Cases[0].Receipt
	if err := r.Validate(); err != nil {
		t.Fatal(err)
	}
	r.Tickets = append(r.Tickets, r.Tickets[0])
	err = r.Validate()
	var domain *vocab.BbxError
	if !errors.As(err, &domain) || domain.Code != "INVALID_JOB_RECEIPT" || domain.Phase != "submit" {
		t.Fatalf("duplicate ticket: %v", err)
	}
}
