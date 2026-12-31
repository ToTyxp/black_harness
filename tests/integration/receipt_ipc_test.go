package integration

import (
	"bytes"
	"fmt"
	"reflect"
	"strings"
	"testing"

	"bbx-go/contracts/cli/receipt"
	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/primitives/jsonstrict"
)

func TestSubmitReceiptWire(t *testing.T) {
	request := strings.Repeat("票", 10000)
	result := worktree.SubmitResult{RequestID: request, RunID: "run", OK: true, Replayed: true}
	for i := 0; i < 100; i++ {
		id := fmt.Sprint(i)
		thread := "th" + id
		bind := worktree.TicketBinding{RequestID: request, RunID: "run", LeaseID: "l" + id, SliceID: "s" + id, InstanceID: "i", AttemptID: "a" + id, Generation: i + 1, ThreadID: &thread}
		result.Tickets = append(result.Tickets, worktree.LeaseTicket{RequestID: bind.RequestID, RunID: bind.RunID, LeaseID: bind.LeaseID, SliceID: bind.SliceID,
			InstanceID: bind.InstanceID, AttemptID: bind.AttemptID, Generation: bind.Generation, Binding: bind, State: "ACTIVE", Branch: "feat/demo"})
	}
	compact, err := receipt.CompactSubmitResult(result)
	if err != nil {
		t.Fatal(err)
	}
	frame, err := receipt.EncodeCLIReceipt(compact, "cli", "submit")
	if err != nil {
		t.Fatal(err)
	}
	if bytes.Count(frame, []byte(request)) != 1 {
		t.Fatal("IPC repeated request identity")
	}
	decoded, err := jsonstrict.Decode(frame)
	if err != nil {
		t.Fatal(err)
	}
	restored, err := receipt.RestoreSubmitResult(decoded.(map[string]any))
	if err != nil || !reflect.DeepEqual(restored, result) {
		t.Fatalf("lost private IPC bindings: %v", err)
	}
	public, err := receipt.EncodeCLIReceipt(restored, "mcp", "submit")
	if err != nil {
		t.Fatal(err)
	}
	if bytes.Contains(public, []byte("binding")) || bytes.Contains(public, []byte("ticket_defaults")) || bytes.Contains(public, []byte("truncated")) || bytes.Count(public, []byte(`"lease_id"`)) != len(result.Tickets) {
		t.Fatal("public submit receipt leaked private IPC data or lost lease identity")
	}
}
