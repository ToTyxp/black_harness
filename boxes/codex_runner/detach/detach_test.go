package detach

import (
	"context"
	"encoding/json"
	"errors"
	"os"
	"reflect"
	"sync"
	"testing"

	"bbx-go/boxes/codex_runner/appserver"
)

type message = appserver.Message

type owner struct {
	root, turn, late                             string
	needed, replied, rejected, unknown, canceled bool
	observed                                     []string
	registration                                 error
}

func (o *owner) SessionID() string { return o.root }
func (o *owner) TurnID() string    { return o.turn }
func (o *owner) StartEvidence() (bool, bool, bool, string, []string) {
	return o.needed, o.replied, o.rejected, o.late, o.observed
}
func (o *owner) RegisterStart(tid string) error { o.turn = tid; return o.registration }
func (o *owner) SetStartUnknown(b bool)         { o.unknown = b }
func (o *owner) CancelStart()                   { o.canceled = true }

type call struct {
	Method string
	Params message
}
type connection struct {
	sync.Mutex
	threads       []string
	done          chan struct{}
	calls         []call
	responses     []message
	forgotten     bool
	beforeRelease func()
	request       func(string, message) (message, error)
}

func (c *connection) Call(_ context.Context, m string, p message) (message, error) {
	c.Lock()
	c.calls = append(c.calls, call{m, p})
	c.Unlock()
	return c.request(m, p)
}
func (c *connection) Respond(m, result message) error {
	if result != nil {
		return errors.New("unexpected acceptance")
	}
	c.responses = append(c.responses, m)
	return nil
}
func (c *connection) ThreadIDs(*appserver.TurnRoute) []string { return c.threads }
func (c *connection) Done() <-chan struct{}                   { return c.done }
func (c *connection) ForgetIfIdle(route *appserver.TurnRoute, prior appserver.RouteSnapshot) bool {
	if c.beforeRelease != nil {
		c.beforeRelease()
	}
	c.forgotten = route.Snapshot().Changed == prior.Changed
	return c.forgotten
}

func TestDetachContract(t *testing.T) {
	var f struct {
		Cases []struct {
			Thread, Turn        string
			Reply               message
			Concurrent, Ordered []call
			Active, Completed   [][2]string
		}
	}
	raw, err := os.ReadFile("../../../tests/fixtures/detach.json")
	if err != nil {
		t.Fatal(err)
	}
	if err = json.Unmarshal(raw, &f); err != nil || len(f.Cases) == 0 {
		t.Fatal(err)
	}
	for _, sample := range f.Cases {
		route := appserver.NewTurnRoute()
		route.Started(sample.Thread, sample.Turn)
		turn := &owner{root: sample.Thread, turn: sample.Turn}
		app := &connection{threads: []string{sample.Thread}}
		app.request = func(method string, params message) (message, error) { return sample.Reply, nil }
		if err := Run(t.Context(), app, route, turn); err != nil {
			t.Fatal(err)
		}
		if !turn.canceled || !app.forgotten || len(app.calls) != len(sample.Concurrent)+len(sample.Ordered) {
			t.Fatal(app.calls)
		}
		byName := map[string]message{}
		for _, row := range app.calls[:len(sample.Concurrent)] {
			byName[row.Method] = row.Params
		}
		for _, row := range sample.Concurrent {
			if !reflect.DeepEqual(byName[row.Method], row.Params) {
				t.Fatal(byName, row)
			}
		}
		if !reflect.DeepEqual(app.calls[len(sample.Concurrent):], sample.Ordered) {
			t.Fatal(app.calls)
		}
		state := route.Snapshot()
		if len(state.Active) != len(sample.Active) || len(state.Completed) != len(sample.Completed) {
			t.Fatal(state)
		}
		for _, pair := range sample.Completed {
			if !state.Completed[appserver.TurnKey{ThreadID: pair[0], TurnID: pair[1]}] {
				t.Fatal(state)
			}
		}
	}
}

func TestDetachTransfersPendingRequests(t *testing.T) {
	route := appserver.NewTurnRoute()
	app := appserver.NewAppServer(t.TempDir(), "pool")
	if !app.Route("r", route) {
		t.Fatal("route unavailable")
	}
	req := message{"id": 2, "method": "item/commandExecution/requestApproval", "params": message{"threadId": "r", "turnId": "t"}}
	if err := app.Dispatch(req); err != nil {
		t.Fatal(err)
	}
	conn := &connection{threads: app.ThreadIDs(route), request: func(string, message) (message, error) { return message{"data": []any{}}, nil }}
	if err := Run(t.Context(), conn, route, &owner{root: "r"}); err != nil {
		t.Fatal(err)
	}
	if len(conn.responses) != 1 || !reflect.DeepEqual(conn.responses[0], req) {
		t.Fatal(conn.responses)
	}
}

func TestLateStart(t *testing.T) {
	r := appserver.NewTurnRoute()
	o := &owner{needed: true, root: "r"}
	if resolveStart(o, r) || !o.unknown {
		t.Fatal("unknown start credited")
	}
	o.replied, o.rejected = true, true
	if !resolveStart(o, r) || o.unknown {
		t.Fatal("rejected start unresolved")
	}
	o.rejected = false
	o.observed = []string{"observed"}
	if !resolveStart(o, r) || o.turn != "observed" {
		t.Fatal(o)
	}
	o.late = "late"
	o.registration = errors.New("disk full")
	if !resolveStart(o, r) || o.turn != "late" || len(r.Snapshot().Active) != 1 {
		t.Fatal("lost interrupt target")
	}
}

func TestInspectEvidence(t *testing.T) {
	route := appserver.NewTurnRoute()
	c := &connection{}
	rows := []any{}
	var callErr error
	c.request = func(string, message) (message, error) { return message{"data": rows}, callErr }
	inspectRoot := func() bool { return inspect(t.Context(), c, route, "r", "r", "t") }
	for _, row := range []any{nil, message{"id": "t", "status": "unknown"}} {
		rows = []any{row}
		if inspectRoot() {
			t.Fatalf("invalid row %v", row)
		}
	}
	rows = []any{message{"id": "t", "status": "inProgress"}}
	if !inspectRoot() || len(route.Snapshot().Active) != 1 {
		t.Fatal("in-progress not observed")
	}
	callErr = &appserver.RPCRejected{}
	if inspectRoot() {
		t.Fatal("in-progress treated as stopped")
	}
	route.Finished("r", "t")
	if !inspectRoot() || seen(route.Snapshot().Completed, "other") {
		t.Fatal("terminal proof rejected")
	}
	if stable(appserver.RouteSnapshot{Children: map[string]bool{"other": true}}, 0, []string{"r"}) {
		t.Fatal("child omitted")
	}
}

func TestIncompleteAndUnstableEvidence(t *testing.T) {
	r := appserver.NewTurnRoute()
	o := &owner{root: "r"}
	c := &connection{threads: []string{"r"}, done: make(chan struct{})}
	c.request = func(string, message) (message, error) { return nil, nil }
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	if err := Run(ctx, c, r, o); !errors.Is(err, context.Canceled) || c.forgotten {
		t.Fatal(err)
	}
	c.request = func(method string, m message) (message, error) {
		if method == "thread/turns/list" {
			return message{"data": []any{}}, nil
		}
		return nil, errors.New("cleanup failed")
	}
	o.turn = "missing"
	if done, err := settle(t.Context(), c, r, o, nil); err != nil || done {
		t.Fatal("missing terminal proof")
	}
	o.turn = ""
	if err := Run(t.Context(), c, r, o); err == nil || err.Error() != "cleanup failed" || c.forgotten {
		t.Fatal(err)
	}
	c.request = func(method string, m message) (message, error) {
		if method == "thread/backgroundTerminals/clean" {
			r.Started("r", "new")
		}
		return message{"data": []any{}}, nil
	}
	if done, err := settle(t.Context(), c, r, o, nil); err != nil || done {
		t.Fatal("ignored revision")
	}
	close(c.done)
	if err := Run(t.Context(), c, r, o); err == nil || err.Error() != "App-server disconnected" || c.forgotten {
		t.Fatal(err)
	}
}

func TestNewTurnDuringRouteRelease(t *testing.T) {
	route := appserver.NewTurnRoute()
	c := &connection{
		threads:       []string{"r"},
		request:       func(string, message) (message, error) { return message{"data": []any{}}, nil },
		beforeRelease: func() { route.Started("r", "late") },
	}
	done, err := settle(t.Context(), c, route, &owner{root: "r"}, map[appserver.TurnKey]bool{})
	if err != nil || done || c.forgotten || len(route.Snapshot().Active) != 1 {
		t.Fatal(done, err, c.forgotten)
	}
}
