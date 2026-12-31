package daemon

import (
	"context"
	"encoding/json"
	"os"
	"path/filepath"
	"testing"
	"time"

	"bbx-go/boxes/codex_runner/stops"
	"bbx-go/contracts/ports/runner"
)

func testIdentity() runner.AttemptIdentity {
	return runner.AttemptIdentity{RequestID: "r", AttemptID: "a", LeaseID: "l", Generation: 1}
}
func interruptRequest() message {
	return message{"action": "interrupt", "lease_id": "l", "generation": 1, "request_id": "r", "attempt_id": "a"}
}
func TestLeaseControl(t *testing.T) {
	raw, err := os.ReadFile("../../../tests/fixtures/leasecontrol.json")
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Cases []struct {
			Allow, Confirmed bool
			Pool, Reason     string
		}
	}
	if err := json.Unmarshal(raw, &fixture); err != nil || len(fixture.Cases) == 0 {
		t.Fatal(err)
	}
	p := newLeases(t.TempDir(), "pool")
	for _, tc := range fixture.Cases {
		r := interruptRequest()
		r["allow_unstarted_fence"] = tc.Allow
		if tc.Pool != "" {
			r["pool_instance_id"] = tc.Pool
		}
		got := p.control(t.Context(), r)
		if got.Confirmed != tc.Confirmed || got.Reason != tc.Reason || tc.Confirmed && !got.ProvesUnstarted(testIdentity()) {
			t.Fatalf("%v: %+v", r, got)
		}
	}
	for _, r := range []message{{}, {"lease_id": "l", "generation": 1}, {"lease_id": "l", "generation": 1, "attempt_id": "a"}} {
		if got := p.control(t.Context(), r); got.Reason != "binding_mismatch" {
			t.Fatal(got)
		}
	}
}

func TestRevokeGrantedAttempt(t *testing.T) {
	p := newLeases(t.TempDir(), "pool")
	id := testIdentity()
	item := &pendingTurn{slot: p.queue(true, time.Unix(0, 0)), identity: &id, revoked: make(chan struct{})}
	p.bindings[leaseKey{"l", 1}] = item
	p.pending[item] = true
	p.admit(time.Unix(1, 0), nil, false)
	r := interruptRequest()
	r["attempt_id"] = "other"
	if proof := p.control(t.Context(), r); proof.Reason != "binding_mismatch" || len(p.slots) != 1 {
		t.Fatal(proof)
	}
	proof := p.control(t.Context(), interruptRequest())
	if !proof.ProvesUnstarted(id) || len(p.slots) != 0 {
		t.Fatal(proof, p.slots)
	}
	result := p.pendingResult(item, false, false)
	if result["status"] != 130 || result["metrics"].(message)["queue_wait_ms"] != 1000.0 {
		t.Fatal(result)
	}
	b := runner.PoolBinding{PoolInstanceID: "pool", LeaseID: "l", Generation: 1}
	if !stops.ReadStop(p.config, "r", "a", b, nil).ProvesUnstarted(id) {
		t.Fatal("withdrawal not durable")
	}
}

func TestPendingWithdrawals(t *testing.T) {
	for _, kind := range []string{"pool_draining", "app_server_error", "turn_cancelled", "stop"} {
		p := newLeases(t.TempDir(), "pool")
		item := &pendingTurn{slot: p.queue(true, time.Now()), revoked: make(chan struct{})}
		p.pending[item] = true
		if p.pendingResult(item, false, false) != nil {
			t.Fatal("unexpected withdrawal")
		}
		if kind == "stop" {
			p.stop(kind)
		}
		p.stopping = kind == "pool_draining"
		got := p.pendingResult(item, kind == "turn_cancelled", kind == "app_server_error")
		if got["reason"] != kind || len(p.waiting) != 0 {
			t.Fatal(got)
		}
	}
}

func TestUnconfirmedReplays(t *testing.T) {
	p := newLeases(t.TempDir(), "pool")
	target := filepath.Join(p.config, "turn-stops")
	if err := os.WriteFile(target, nil, 0600); err != nil {
		t.Fatal(err)
	}
	id := testIdentity()
	u := &unstartedTurn{id, "old"}
	if proof := p.persist(u); proof.Reason != "stop_unconfirmed" || p.phase != draining {
		t.Fatal(proof)
	}
	r := interruptRequest()
	r["pool_instance_id"] = "old"
	r["attempt_id"] = "other"
	if proof := p.control(t.Context(), r); proof.Reason != "binding_mismatch" {
		t.Fatal(proof)
	}
	r["attempt_id"] = "a"
	if proof := p.control(t.Context(), r); proof.Reason != "stop_unconfirmed" {
		t.Fatal(proof)
	}
	result := message{"pool_instance_id": "old"}
	u.markUnconfirmed(p.config, result)
	if result["pool_instance_id"] != nil || result["start_unknown"] != true || result["stop_unconfirmed"] != true || result["can_retry_salvage"] != false {
		t.Fatal(result)
	}
	if err := os.Remove(target); err != nil {
		t.Fatal(err)
	}
	p.forgetPersisted()
	if len(p.bindings) != 0 {
		t.Fatal(p.bindings)
	}
	result["pool_instance_id"] = "old"
	u.markUnconfirmed(p.config, result)
	if result["pool_instance_id"] != "old" {
		t.Fatal(result)
	}
}

type boundSample struct {
	binding runner.PoolBinding
	settled chan struct{}
}

func (s *boundSample) Binding() runner.PoolBinding   { return s.binding }
func (s *boundSample) Request() message              { return message{"request_id": "r"} }
func (s *boundSample) AttemptID() string             { return "a" }
func (s *boundSample) FinalSettled() <-chan struct{} { return s.settled }
func testBound() *boundSample {
	thread, turn := "thread", "turn"
	return &boundSample{runner.PoolBinding{PoolInstanceID: "pool", ThreadID: &thread, TurnID: &turn, LeaseID: "l", Generation: 1}, make(chan struct{})}
}

func TestBoundControl(t *testing.T) {
	p := newLeases(t.TempDir(), "pool")
	key := leaseKey{"l", 1}
	turn := testBound()
	active := &activeTurn{turn, func() {}}
	p.bindings[key] = active
	r := interruptRequest()
	r["pool_instance_id"] = "pool"
	r["thread_id"] = "wrong"
	if got := p.control(t.Context(), r); got.Reason != "binding_mismatch" {
		t.Fatal(got)
	}
	delete(r, "thread_id")
	r["action"] = "confirm_stopped"
	if got := p.control(t.Context(), r); got.Reason != "stop_unconfirmed" {
		t.Fatal(got)
	}
	turn.binding.TurnID = nil
	if got := p.control(t.Context(), r); got.Reason != "binding_unknown" {
		t.Fatal(got)
	}
	r["action"] = "interrupt"
	r["thread_id"] = "thread"
	if got := p.control(t.Context(), r); got.Reason != "binding_unknown" {
		t.Fatal(got)
	}
	delete(r, "thread_id")
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	if got := p.control(ctx, r); got.Reason != "stop_unconfirmed" {
		t.Fatal(got)
	}
	close(turn.settled)
	active.cancel = func() { p.bindings[key] = &unstartedTurn{testIdentity(), "pool"} }
	if got := p.control(t.Context(), r); got.Reason != "stop_unconfirmed" {
		t.Fatal(got)
	}
	p.bindings[key] = active
	active.cancel = func() { delete(p.bindings, key) }
	if got := p.control(t.Context(), r); got.Reason != "binding_unknown" {
		t.Fatal(got)
	}
	turn.binding = testBound().binding
	p.bindings[key] = active
	active.cancel = func() { p.bindings[key] = &stoppedTurn{turn.binding, "r", "a"} }
	if got := p.control(t.Context(), r); !got.Confirmed || got.Reason != "stopped" {
		t.Fatal(got)
	}
	if got := p.control(t.Context(), r); !got.Confirmed {
		t.Fatal(got)
	}
	p.forgetPersisted()
	if len(p.bindings) == 0 {
		t.Fatal("lost in-memory proof")
	}
	if err := stops.RecordStop(p.config, "r", "a", turn.binding); err != nil {
		t.Fatal(err)
	}
	r = interruptRequest()
	r["attempt_id"] = "next"
	r["allow_unstarted_fence"] = true
	if got := p.control(t.Context(), r); !got.Confirmed || got.Reason != "not_started" {
		t.Fatal(got)
	}
	p.bindings[key] = &stoppedTurn{turn.binding, "r", "a"}
	p.forgetPersisted()
	if len(p.bindings) != 0 {
		t.Fatal("durable proof not released")
	}
}
