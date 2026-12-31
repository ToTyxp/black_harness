package turn

import (
	"context"
	"errors"
	"reflect"
	"slices"
	"strings"
	"testing"

	"bbx-go/boxes/codex_runner/appserver"
	"bbx-go/contracts/ports/runner"
	"bbx-go/vocab"
)

type fixedRPC struct {
	*appserver.AppServer
	call func(context.Context, string, Message) (Message, error)
}

func (a *fixedRPC) Call(ctx context.Context, m string, p Message) (Message, error) {
	return a.call(ctx, m, p)
}
func app() *fixedRPC { return &fixedRPC{AppServer: appserver.NewAppServer("", "pool")} }
func fixed(reply Message, err error) func(context.Context, string, Message) (Message, error) {
	return func(context.Context, string, Message) (Message, error) { return reply, err }
}

func TestThreadBinding(t *testing.T) {
	c := frozen(t, "runnerstart")
	a := app()
	reply := c["response"].(Message)
	a.call = func(ctx context.Context, method string, params Message) (Message, error) {
		if method != c["method"] || !reflect.DeepEqual(params, c["params"]) {
			t.Errorf("open %s %+v", method, params)
		}
		return reply, nil
	}
	tr, err := New(a, request(t), TurnOptions{})
	must(t, err)
	_, err = tr.OpenThread(t.Context(), Message{})
	must(t, err)
	if tr.Snapshot(false)["model"] != c["model"] {
		t.Fatal("model binding")
	}
	reply["serviceTier"] = "fast"
	must(t, tr.applySettings(reply, true))
	if tr.HasStartCall() {
		t.Fatal("unexpected start")
	}
	a.call = fixed(Message{"turnId": "turn"}, nil)
	must(t, tr.begin(t.Context(), nil))
	if !tr.HasStartCall() || tr.TurnID() != "turn" {
		t.Fatal("missing confirmed turn")
	}
	tr.CancelStart()
	other, err := New(a, request(t), TurnOptions{})
	must(t, err)
	a.call = fixed(reply, nil)
	if _, err = other.OpenThread(t.Context(), Message{}); err == nil {
		t.Fatal("busy route reclaimed")
	}
}

func TestOpenErrors(t *testing.T) {
	for _, reply := range []Message{{}, {"thread": Message{"id": "other"}}, {"thread": Message{"id": "s"}}, {"thread": Message{"id": "s", "cwd": "/repo"}}} {
		a := app()
		a.call = fixed(reply, nil)
		tr, err := New(a, request(t), TurnOptions{})
		must(t, err)
		if _, err = tr.OpenThread(t.Context(), Message{}); err == nil {
			t.Fatalf("accepted %v", reply)
		}
	}
	a := app()
	a.call = fixed(nil, context.Canceled)
	tr, err := New(a, request(t), TurnOptions{})
	must(t, err)
	if _, err := tr.OpenThread(t.Context(), Message{}); !errors.Is(err, context.Canceled) {
		t.Fatal(err)
	}
	tr.CancelStart()
	must(t, tr.Detach(t.Context()))
}

func withBudget(t *testing.T) *Turn {
	t.Helper()
	req := request(t)
	req["budget"] = Message{"max_attempts": 2, "attempt_id": "one", "frozen_model": "fixed"}
	req["effort"] = "medium"
	req["output_schema"] = Message{"type": "object"}
	tr, err := New(app(), req, TurnOptions{})
	must(t, err)
	tr.resolved = "fixed"
	return tr
}

func TestBudgetLimits(t *testing.T) {
	for _, tc := range []struct {
		change func(*Turn)
		reason string
	}{
		{func(tr *Turn) { tr.budget.MaxParallel = 0 }, "limits"},
		{func(tr *Turn) { tr.budget.MaxAttempts = vocab.Integer{} }, "limits"},
		{func(tr *Turn) { tr.budget.MaxAttempts = vocab.IntegerOf(-1) }, "limits"},
		{func(tr *Turn) { tr.attemptID = " " }, "reservation"},
		{func(tr *Turn) { tr.started = []string{"x", "y"} }, "limit reached"},
		{func(tr *Turn) { d := 0.0; tr.budget.DeadlineTS = &d }, "deadline"},
		{func(tr *Turn) { tr.resolved = "wrong" }, "model"},
		{func(tr *Turn) { tr.budget.MaxEffort = "bad" }, "effort"},
	} {
		tr := withBudget(t)
		tc.change(tr)
		if err := tr.begin(t.Context(), nil); err == nil || !strings.Contains(err.Error(), tc.reason) || tr.HasStartCall() {
			t.Errorf("%s: %v", tc.reason, err)
		}
	}
	tr := withBudget(t)
	if err := tr.checkSettings(Message{"model": "drift"}, false); err == nil {
		t.Error("drift")
	}
	if err := tr.checkSettings(Message{"effort": "invalid"}, false); err == nil {
		t.Error("effort")
	}
	tr.budget.FrozenModel = nil
	params := Message{}
	must(t, tr.checkBudget(params))
	if params["effort"] != "medium" {
		t.Fatalf("missing budget projection %v", params)
	}
	if err := tr.checkSettings(Message{"model": "fixed"}, false); err != nil {
		t.Fatal(err)
	}
}

func TestDurableAttempts(t *testing.T) {
	tr := withBudget(t)
	tier := "fast"
	tr.app.(*fixedRPC).call = fixed(Message{"turn": Message{"id": "t"}}, nil)
	var order []string
	tr.options.PersistStart = func(_ *Turn, id string) error { order = append(order, "persist:"+id); return nil }
	tr.options.ConfirmStart = func(_ context.Context, id string, b *runner.PoolBinding) error {
		if b.LeaseID != "lease" || *b.TurnID != "t" {
			t.Errorf("bad stop binding %+v", b)
		}
		order = append(order, "confirm:"+id)
		return nil
	}
	must(t, tr.begin(t.Context(), &tier))
	if !slices.Equal(order, []string{"persist:", "persist:t", "confirm:one"}) || tr.StartUnknown() {
		t.Fatal(order)
	}
	if err := tr.begin(t.Context(), nil); err == nil {
		t.Fatal("no allocator")
	}
	for _, v := range []*string{nil, optional("one")} {
		tr.options.ReserveAttempt = func(context.Context, string) (*string, error) { return v, nil }
		if err := tr.begin(t.Context(), nil); err == nil {
			t.Fatal("missing or reused reservation")
		}
	}
	tr.options.ReserveAttempt = func(context.Context, string) (*string, error) { return nil, context.Canceled }
	if err := tr.begin(t.Context(), nil); !errors.Is(err, context.Canceled) {
		t.Fatal(err)
	}
	tr.options.ReserveAttempt = func(context.Context, string) (*string, error) { return optional("two"), nil }
	must(t, tr.begin(t.Context(), nil))
	if !slices.Equal(tr.StartedAttemptIDs(), []string{"one", "two"}) {
		t.Fatal("incorrect budget charge")
	}
}

func TestStartErrors(t *testing.T) {
	for _, tc := range []struct {
		adjust func(*Turn)
		reason string
	}{
		{func(tr *Turn) {
			tr.options.PersistStart = func(*Turn, string) error { return errors.New("pending error") }
		}, "pending error"},
		{func(tr *Turn) {
			tr.options.PersistStart = func(_ *Turn, id string) error {
				if id != "" {
					return errors.New("promote")
				}
				return nil
			}
		}, "promote"},
		{func(tr *Turn) { tr.app.(*fixedRPC).call = fixed(nil, &appserver.RPCRejected{Payload: "rejected"}) }, "rejected"},
		{func(tr *Turn) { tr.app.(*fixedRPC).call = fixed(Message{}, nil) }, "invalid turn ID"},
		{func(tr *Turn) {
			tr.options.ConfirmStart = func(context.Context, string, *runner.PoolBinding) error { return errors.New("charge refused") }
		}, "charge refused"},
		{func(tr *Turn) { tr.app.(*fixedRPC).call = fixed(Message{"turnId": "t", "model": "drift"}, nil) }, "drift"},
	} {
		tr := withBudget(t)
		tr.app.(*fixedRPC).call = fixed(Message{"turnId": "t"}, nil)
		tc.adjust(tr)
		if err := tr.begin(t.Context(), nil); err == nil || !strings.Contains(err.Error(), tc.reason) {
			t.Errorf("%s: %v", tc.reason, err)
		}
	}
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	if err := withBudget(t).begin(ctx, nil); !errors.Is(err, context.Canceled) {
		t.Fatal(err)
	}
}

func TestLateEvidence(t *testing.T) {
	tr := withBudget(t)
	ctx, cancel := context.WithCancel(t.Context())
	defer cancel()
	late := make(chan struct{})
	tr.app.(*fixedRPC).call = func(context.Context, string, Message) (Message, error) {
		cancel()
		<-late
		return Message{"turnId": "late"}, nil
	}
	if err := tr.begin(ctx, nil); !errors.Is(err, context.Canceled) || !tr.StartUnknown() {
		t.Fatal(err)
	}
	tr.route.Started("s", "late")
	if needed, replied, _, _, ids := tr.StartEvidence(); !needed || replied || !slices.Equal(ids, []string{"late"}) {
		t.Fatal("late turn not observed")
	}
	close(late)
	<-tr.start.done
	if needed, replied, rejected, tid, _ := tr.StartEvidence(); !needed || !replied || rejected || tid != "late" {
		t.Fatal("late start reply lost")
	}
}

func TestFailedPromotionRemainsChargedOnce(t *testing.T) {
	tr := withBudget(t)
	tr.app.(*fixedRPC).call = fixed(Message{"turnId": "late"}, nil)
	writeErr := errors.New("promotion failed")
	tr.options.PersistStart = func(_ *Turn, tid string) error {
		if tid != "" {
			return writeErr
		}
		return nil
	}
	if err := tr.begin(t.Context(), nil); !errors.Is(err, writeErr) {
		t.Fatal(err)
	}
	tr.route.Finished("s", "late")
	needed, _, _, _, observed := tr.StartEvidence()
	if needed || !slices.Equal(observed, []string{"late"}) || tr.TurnID() != "" {
		t.Fatal("charged attempt must not be registered again")
	}
	must(t, tr.Detach(t.Context()))
	if !slices.Equal(tr.StartedAttemptIDs(), []string{"one"}) {
		t.Fatal("duplicate charge")
	}
}
