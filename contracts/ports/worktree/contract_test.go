package worktree

import (
	"encoding/json"
	"errors"
	"os"
	"reflect"
	"slices"
	"testing"

	"bbx-go/contracts/primitives/batchedits"
	"bbx-go/vocab"
)

func TestWorktreePortContract(t *testing.T) {
	data, err := os.ReadFile("../../../tests/fixtures/worktreeport.json")
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Coordinators, Fields, Healable []string
		Open                           []LeaseState
		Cases                          []struct {
			Receipt SubmitResult
			Verify  VerifyResult
		}
	}
	if err := json.Unmarshal(data, &fixture); err != nil {
		t.Fatal(err)
	}
	fields := SliceSpecFields()
	slices.Sort(fields)
	if !slices.Equal(fields, fixture.Fields) || !slices.Equal(BranchCoordinators(), fixture.Coordinators) {
		t.Fatalf("fields %v, coordinators %v", fields, BranchCoordinators())
	}
	for _, state := range []LeaseState{LeaseActive, LeaseSubmitted, LeaseUnknown, LeaseEscalated, LeaseAbsorbed, LeaseAborted} {
		if !state.Valid() || state.Open() != slices.Contains(fixture.Open, state) {
			t.Errorf("wrong lease classification: %s", state)
		}
	}
	for _, reason := range fixture.Healable {
		if !AutoHealable(reason) {
			t.Errorf("manual repair selected for %s", reason)
		}
	}
	if AutoHealable("VERIFY_TIMEOUT") || LeaseState("OTHER").Valid() {
		t.Fatal("unexpected state accepted")
	}
	if len(fixture.Cases) == 0 {
		t.Fatal("missing frozen receipt cases")
	}
	for _, c := range fixture.Cases {
		if err := c.Receipt.Validate(); err != nil {
			t.Fatal(err)
		}
		if err := c.Verify.Validate(); err != nil {
			t.Fatal(err)
		}
	}
}

func TestReceiptIdentity(t *testing.T) {
	binding := TicketBinding{RequestID: "r", LeaseID: "l", Generation: 1, InstanceID: "i", RunID: "u", SliceID: "s", AttemptID: "a"}
	ticket := LeaseTicket{RequestID: "r", LeaseID: "l", Branch: "branch", Generation: 1, InstanceID: "i", RunID: "u", SliceID: "s", AttemptID: "a", State: LeaseSubmitted, Binding: binding}
	checkRejected := func(err error) {
		t.Helper()
		var domain *vocab.BbxError
		if !errors.As(err, &domain) || domain.Code != "INVALID_JOB_RECEIPT" || domain.Phase != "submit" {
			t.Fatalf("want INVALID_JOB_RECEIPT, got %v", err)
		}
	}
	for _, sep := range []string{"\x1c", "\x1d", "\x1e", "\x1f"} {
		b := binding
		b.RequestID = "\t" + sep + "\u3000"
		checkRejected(b.Validate())
		v := ticket
		v.Branch = sep
		checkRejected(v.Validate())
		v.Branch += "x"
		if err := v.Validate(); err != nil {
			t.Fatalf("nonempty branch: %v", err)
		}
	}
	for _, field := range []string{"RequestID", "LeaseID", "InstanceID", "RunID", "SliceID", "AttemptID"} {
		b := binding
		reflect.ValueOf(&b).Elem().FieldByName(field).SetString(" \t")
		checkRejected(b.Validate())
		changed := ticket
		reflect.ValueOf(&changed).Elem().FieldByName(field).SetString("different")
		checkRejected(changed.Validate())
	}
	for _, mutate := range []func(*LeaseTicket){
		func(v *LeaseTicket) { v.Generation = 0; v.Binding.Generation = 0 },
		func(v *LeaseTicket) { v.Generation++ },
		func(v *LeaseTicket) { v.State = "other" },
		func(v *LeaseTicket) { v.Branch = " " },
	} {
		v := ticket
		mutate(&v)
		checkRejected(v.Validate())
	}
	valid := SubmitResult{RequestID: "r", RunID: "u", Tickets: []LeaseTicket{ticket}, OK: true}
	for _, mutate := range []func(*SubmitResult){
		func(r *SubmitResult) { r.OK = false },
		func(r *SubmitResult) { r.Tickets = nil },
		func(r *SubmitResult) { r.RequestID = "other" },
		func(r *SubmitResult) { r.RunID = "other" },
		func(r *SubmitResult) { r.Tickets = append(r.Tickets, ticket) },
		func(r *SubmitResult) { r.Tickets[0].Binding.Generation++ },
	} {
		r := valid
		r.Tickets = slices.Clone(r.Tickets)
		mutate(&r)
		checkRejected(r.Validate())
	}
}

func TestVerificationTimings(t *testing.T) {
	for _, result := range []VerifyResult{{SetupMS: -1}, {ExecMS: -1}, {PostcheckMS: -1}, {QueueWaitMS: -1}} {
		if err := result.Validate(); err == nil || err.Error() != "Invalid verification result" {
			t.Fatalf("bad timing accepted: %+v %v", result, err)
		}
	}
}

func TestSliceEdits(t *testing.T) {
	spec := SliceSpec{Intent: "add", VerifyCmd: "go test"}
	if err := spec.Validate(); err != nil {
		t.Fatal(err)
	}
	spec.Edits = []batchedits.BatchEdit{{Op: "unknown", Path: "f"}}
	if err := spec.Validate(); err == nil {
		t.Fatal("invalid edit accepted")
	}
}

func TestFrozenHandoff(t *testing.T) {
	plan := "first"
	child := MergedChildRecord{ChangedFiles: []string{"f"}, MergeParents: []vocab.CommitOID{"p"}}
	receipt := MergeReceipt{RunIDs: []string{"r"}, SliceDispositions: map[string]map[string]string{"r": {"s": "engine_landed"}}, MergedChild: &child}
	review := BranchReviewSnapshot{
		BaseSources:    map[string]string{"f": "before"},
		Contract:       BranchContract{Plan: &plan, Protect: []string{"src"}},
		Reviews:        []BranchReviewRecord{{PlanSHA256: &plan}},
		MergedChildren: []MergedChildRecord{child},
	}
	pinned, original := receipt.Frozen(), review.Frozen()
	receipt.SliceDispositions["r"]["s"] = "coordinator_resolved"
	receipt.RunIDs[0] = "changed"
	delete(receipt.SliceDispositions, "r")
	child.ChangedFiles[0] = "g"
	child.MergeParents[0] = "q"
	review.BaseSources["f"] = "after"
	plan = "second"
	review.Contract.Protect[0] = "other"
	if pinned.SliceDispositions["r"]["s"] != "engine_landed" || pinned.RunIDs[0] != "r" || pinned.MergedChild.ChangedFiles[0] != "f" {
		t.Fatal("merge receipt changed after handoff")
	}
	if original.BaseSources["f"] != "before" || *original.Contract.Plan != "first" || *original.Reviews[0].PlanSHA256 != "first" || original.Contract.Protect[0] != "src" || original.MergedChildren[0].MergeParents[0] != "p" {
		t.Fatal("review snapshot changed after handoff")
	}
	if empty := (MergeReceipt{}).Frozen(); empty.MergedChild != nil || empty.SliceDispositions != nil {
		t.Fatal("empty receipt acquired data")
	}
}
