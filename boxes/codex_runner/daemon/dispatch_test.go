package daemon

import (
	"context"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"testing"
	"time"

	"bbx-go/boxes/codex_runner/appserver"
	"bbx-go/boxes/codex_runner/catalog"
	"bbx-go/boxes/codex_runner/defaults"
	"bbx-go/boxes/codex_runner/stops"
)

type dispatchApp struct {
	*appserver.AppServer
	done chan struct{}
	call func(context.Context, string, message) (message, error)
}

func (app *dispatchApp) Done() <-chan struct{} { return app.done }
func (app *dispatchApp) Call(ctx context.Context, method string, arg message) (message, error) {
	if method == "model/list" {
		return message{"data": []any{}}, nil
	}
	if app.call != nil {
		return app.call(ctx, method, arg)
	}
	return nil, &appserver.RPCRejected{Payload: message{"code": -1, "message": "fixed rejection"}}
}
func dispatchBroker(t *testing.T) (*broker, *dispatchApp) {
	t.Helper()
	b := testBroker(t)
	app := &dispatchApp{AppServer: b.child.(*appserver.AppServer), done: make(chan struct{})}
	b.child = app
	b.catalog = catalog.New(app, nil)
	t.Cleanup(b.catalog.CloseCatalogRefresh)
	return b, app
}

func TestDispatch(t *testing.T) {
	raw, err := os.ReadFile("../../../tests/fixtures/dispatch.json")
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Cases []struct {
			Deadline *float64
			Expired  bool
		}
	}
	if err = json.Unmarshal(raw, &fixture); err != nil || len(fixture.Cases) == 0 {
		t.Fatal(err)
	}
	for _, tc := range fixture.Cases {
		b, _ := dispatchBroker(t)
		req := testRequest(t, true)
		if tc.Deadline != nil {
			req["budget"].(message)["deadline_ts"] = *tc.Deadline
		}
		c, _ := pipe(t)
		tr, err := b.newTurn(req, c)
		if err != nil {
			t.Fatal(err)
		}
		if expired := budgetDeadlineExpired(tr.Budget(), time.Unix(10, 0)); expired != tc.Expired {
			t.Fatal(expired)
		}
	}
}

func TestDispatchDeadline(t *testing.T) {
	b, _ := dispatchBroker(t)
	req := testRequest(t, true)
	req["budget"].(message)["deadline_ts"] = 1
	frame := exchange(t, b.pool, message{"token": b.token, "action": "run", "identity": b.identity, "turn": req}, b.runTurn)
	if frame["frame_type"] != "result" || frame["reason"] != "budget_rejected" || frame["status"] != 64 {
		t.Fatal(frame)
	}
	if len(b.turns) != 0 || len(b.pending) != 0 || len(b.slots) != 0 {
		t.Fatal("leaked slot")
	}
	if found, err := stops.HasRecord(b.config, testIdentity()); !found || err != nil {
		t.Fatal("missing unused reservation", err)
	}
}

func TestDispatchInvalid(t *testing.T) {
	b, _ := dispatchBroker(t)
	c, _ := pipe(t)
	if err := b.runTurn(t.Context(), message{}, c); err == nil {
		t.Fatal("missing turn")
	}
	if err := b.runTurn(t.Context(), message{"identity": b.identity, "turn": message{}}, c); err == nil {
		t.Fatal("missing sandbox")
	}
	if err := b.runTurn(t.Context(), message{"identity": b.identity, "turn": message{"sandbox_policy": message{}}}, c); err == nil {
		t.Fatal("empty sandbox")
	}
	if err := sendResult(t.Context(), c, message{"final": make(chan string)}); err == nil {
		t.Fatal("invalid frame")
	}
	path := filepath.Join(t.TempDir(), "file")
	if err := os.WriteFile(path, nil, 0600); err != nil {
		t.Fatal(err)
	}
	if err := createTemporary(filepath.Join(path, "child")); err == nil {
		t.Fatal("created under a file")
	}
}

func TestAdmissionRaces(t *testing.T) {
	b, _ := dispatchBroker(t)
	c, _ := pipe(t)
	req := testRequest(t, false)
	item, key, _, _ := b.register(b.identity, req)
	item.slot = b.queue(false, time.Now())
	item.sandbox = message{"turn_tmp": t.TempDir()}
	if _, reply, err := b.activate(t.Context(), req, c, item, key); err != nil || reply["reason"] != "turn_tmp_unavailable" {
		t.Fatal(reply, err)
	}
	if _, reply, err := b.activate(t.Context(), req, c, item, key); err != nil || reply["reason"] != "turn_cancelled" {
		t.Fatal(reply, err)
	}
	item, key, _, _ = b.register(b.identity, req)
	req["expected_pool_instance_id"] = "other"
	if _, reply, err := b.activate(t.Context(), req, c, item, key); err != nil || reply["reason"] != "POOL_BINDING_MISMATCH" {
		t.Fatal(reply, err)
	}
	b.phase = draining
	canceled, cancel := context.WithCancel(t.Context())
	cancel()
	if reply, err := b.dispatch(canceled, req, c, item, key); err != nil || reply["reason"] != "turn_cancelled" {
		t.Fatal(reply, err)
	}
	tr, err := b.newTurn(req, c)
	if err != nil {
		t.Fatal(err)
	}
	r := reservation{b, c, tr}
	if _, err := r.reserve(canceled, "base"); !errors.Is(err, context.Canceled) {
		t.Fatal(err)
	}
}

func TestRunningEvents(t *testing.T) {
	for _, kind := range []string{"rejected", "app_server_error", "turn_interrupted", "turn_cancelled", "disconnected"} {
		t.Run(kind, func(t *testing.T) {
			b, app := dispatchBroker(t)
			c, _ := pipe(t)
			request := testRequest(t, true)
			item, key, _, _ := b.register(b.identity, request)
			item.slot = b.queue(false, time.Now())
			b.admit(time.Now(), nil, false)
			x, early, err := b.activate(t.Context(), request, c, item, key)
			if err != nil || early != nil || x == nil {
				t.Fatal(err, early)
			}
			if kind != "rejected" {
				signal := make(chan struct{}, 1)
				app.call = func(ctx context.Context, _ string, _ message) (message, error) {
					signal <- struct{}{}
					<-ctx.Done()
					return nil, ctx.Err()
				}
				go func() {
					<-signal
					switch kind {
					case "app_server_error":
						close(app.done)
					case "turn_interrupted":
						x.active.cancel()
					default:
						c.canceled = kind == "turn_cancelled"
						close(c.done)
					}
				}()
			}
			limit := time.AfterFunc(defaults.PoolRequestTimeout, x.active.cancel)
			defer limit.Stop()
			result := b.execute(x, c)
			if kind == "disconnected" {
				if result != nil {
					t.Fatal(result)
				}
			} else if kind == "rejected" {
				if result["status"] == 0 {
					t.Fatal("rejection not propagated")
				}
			} else if result["reason"] != kind {
				t.Fatal(result)
			}
		})
	}
}

func TestDispatchedTurnReply(t *testing.T) {
	b, _ := dispatchBroker(t)
	frame := exchange(t, b.pool, message{"action": "run", "token": b.token, "identity": b.identity, "turn": testRequest(t, false)}, b.runTurn)
	if frame["frame_type"] != "result" || frame["status"] == 0 {
		t.Fatal(frame)
	}
	metrics := message{"tok_per_sec": 3}
	b.rememberUsage(&liveSample{&simulated{boundSample: testBound()}}, message{"metrics": metrics})
	metrics["tok_per_sec"] = 9
	if b.status(true)["recent_tok_per_sec"] != 3 {
		t.Fatal("result leaked into recent pool metrics")
	}
}
