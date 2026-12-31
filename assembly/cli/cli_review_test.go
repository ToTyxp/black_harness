package cli_test

import (
	"encoding/json"
	"errors"
	"os"
	"reflect"
	"testing"

	"bbx-go/assembly/cli"
	"bbx-go/assembly/container"
	"bbx-go/contracts/cli/grammar"
	"bbx-go/contracts/ports/ledger"
	"bbx-go/contracts/ports/review"
	"bbx-go/vocab"
)

type deliveryCase struct {
	Command  string
	Args     map[string]any
	EventID  string `json:"event_id"`
	Port     json.RawMessage
	PortExit int `json:"port_exit"`
	Expected struct {
		Receipt map[string]any
		Exit    int
		Event   *ledger.FactEventInput
		Request *review.ReviewRequest
	}
}

func deliveryCases(t *testing.T, id string) []deliveryCase {
	t.Helper()
	raw, err := os.ReadFile("../../tests/fixtures/" + id + ".json")
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Baseline string
		Cases    []deliveryCase
	}
	if err := json.Unmarshal(raw, &fixture); err != nil {
		t.Fatal(err)
	}
	if fixture.Baseline != "34b70c13aa33e8052f001f2d97695b91aea87f88" || len(fixture.Cases) == 0 {
		t.Fatal("missing CLI fixtures")
	}
	return fixture.Cases
}

type deliveryLog struct {
	ledger.FactLedgerPort
	id       string
	recorded *ledger.FactEventInput
	calls    int
}

func (l *deliveryLog) AppendEvent(input ledger.FactEventInput) (vocab.EventID, error) {
	l.calls++
	l.recorded = &input
	return vocab.EventID(l.id), nil
}

func (tc deliveryCase) check(t *testing.T, log *deliveryLog, receipt map[string]any, code int, err error) {
	t.Helper()
	if err != nil || code != tc.Expected.Exit || log.calls > 1 {
		t.Fatalf("exit %d err %v ledger calls %d", code, err, log.calls)
	}
	if log.recorded != nil {
		if log.recorded.DurationMS < 0 {
			t.Fatal("negative ledger duration")
		}
		log.recorded.DurationMS = 0
	}
	if !reflect.DeepEqual(log.recorded, tc.Expected.Event) {
		t.Fatalf("event %+v, want %+v", log.recorded, tc.Expected.Event)
	}
	data, err := json.Marshal(receipt)
	if err != nil {
		t.Fatal(err)
	}
	var got map[string]any
	if err := json.Unmarshal(data, &got); err != nil || !reflect.DeepEqual(got, tc.Expected.Receipt) {
		t.Fatalf("got %s, want %v, err %v", data, tc.Expected.Receipt, err)
	}
}

type reviewHandlerPort struct {
	got     review.ReviewRequest
	outcome review.ReviewOutcome
	err     error
}

func (p *reviewHandlerPort) RunReview(req review.ReviewRequest) (review.ReviewOutcome, error) {
	p.got = req
	return p.outcome, p.err
}

func TestCLIReviewContract(t *testing.T) {
	for _, tc := range deliveryCases(t, "cli_review") {
		var body map[string]any
		if err := json.Unmarshal(tc.Port, &body); err != nil {
			t.Fatal(err)
		}
		log := &deliveryLog{id: tc.EventID}
		port := &reviewHandlerPort{outcome: review.NewReviewOutcome(body, tc.PortExit)}
		args := grammar.Namespace{Command: tc.Command, Values: tc.Args}
		if paths, ok := tc.Args["protect"].([]any); ok {
			values := []string{}
			for _, item := range paths {
				values = append(values, item.(string))
			}
			args.Values["protect"] = values
		}
		rt := &container.RuntimeContainer{Review: port, Ledger: log}
		result, code, err := cli.HandleReview(rt, args)
		tc.check(t, log, result, code, err)
		if !reflect.DeepEqual(port.got, *tc.Expected.Request) {
			t.Fatalf("got %+v want %+v", port.got, tc.Expected.Request)
		}
		if !reflect.DeepEqual(port.outcome.ToDict(), body) {
			t.Fatal("mutated original review outcome")
		}
	}
	fail := errors.New("could not pin review")
	rt := &container.RuntimeContainer{Review: &reviewHandlerPort{err: fail}}
	data, _, err := cli.HandleReview(rt, grammar.Namespace{Values: map[string]any{"repo": "/repo", "branch": "feat/demo"}})
	if data != nil || !errors.Is(err, fail) {
		t.Fatalf("lost review failure %v %v", data, err)
	}
}
