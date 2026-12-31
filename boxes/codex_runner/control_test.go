package codexrunner

import (
	"errors"
	"net"
	"os"
	"path/filepath"
	"reflect"
	"testing"
	"time"

	"bbx-go/boxes/codex_runner/transport"
	"bbx-go/contracts/ports/runner"
)

func TestRunnerControl(t *testing.T) {
	r := local(t, options(t))
	c := sample(t, "runnercontrol")
	id := runner.AttemptIdentity{RequestID: "r", AttemptID: "a", LeaseID: "lease", Generation: 1}
	b := runner.PoolBinding{PoolInstanceID: "pool", LeaseID: "lease", Generation: 1}
	interrupt, err := r.InterruptTurn(nil, "lease", 1, nil, nil, nil, nil, false)
	must(t, err)
	confirm, err := r.ConfirmTurnStopped(b)
	must(t, err)
	recorded, err := r.RecordedStop(id, nil, nil, nil)
	must(t, err)
	drained, err := r.DrainPool(1)
	must(t, err)
	got := observed(t, message{"interrupt": interrupt, "confirm": confirm, "recorded": recorded, "drained": drained})
	if !reflect.DeepEqual(c, got) {
		t.Fatal(got)
	}
	wireID := observed(t, id)
	r = withPeer(t, func(req message) message {
		if req["allow_unstarted_fence"] == true {
			return message{"confirmed": true, "reason": "not_started", "pool_instance_id": "pool", "unstarted": wireID}
		}
		return message{"confirmed": true, "pool_instance_id": "pool", "thread_id": "thread", "turn_id": "turn"}
	})
	proof, err := r.InterruptTurn(nil, "lease", 1, nil, nil, &id.RequestID, &id.AttemptID, true)
	must(t, err)
	if !proof.ProvesUnstarted(id) {
		t.Fatal(proof)
	}
	bound, err := r.InterruptTurn(&b.PoolInstanceID, "lease", 1, nil, nil, nil, nil, false)
	must(t, err)
	if !bound.Confirmed || *bound.TurnID != "turn" {
		t.Fatal(bound)
	}
	t.Run("truncated_reply", checkTruncatedStopReply)
}

type stopReplyTransport struct {
	fixedTransport
	client net.Conn
}

func (p stopReplyTransport) Connect(string, message, time.Duration) (net.Conn, error) {
	return p.client, nil
}

func checkTruncatedStopReply(t *testing.T) {
	b := runner.PoolBinding{PoolInstanceID: "pool", LeaseID: "lease", Generation: 1}
	r := withPeer(t, nil)
	client, peer := net.Pipe()
	r.options.Transport = stopReplyTransport{client: client}
	done := make(chan struct{})
	go func() {
		defer close(done)
		defer peer.Close()
		req, err := transport.NewLineReader(peer).Read(nil, nil)
		if err != nil || req["action"] != "confirm_stopped" || req["token"] != "fixed" ||
			req["pool_instance_id"] != b.PoolInstanceID || req["lease_id"] != b.LeaseID || req["generation"] != b.Generation {
			t.Errorf("stop request = %v, err = %v", req, err)
			return
		}
		// A pipe write completes only once the client has begun reading.
		// Closing immediately can instead fail Exchange during deadline reset.
		if _, err := peer.Write([]byte(`{"confirmed":true`)); err != nil {
			t.Errorf("truncated reply was not read: %v", err)
		}
	}()
	lost, err := r.ConfirmTurnStopped(b)
	client.Close()
	<-done
	must(t, err)
	if lost != (runner.StopConfirmation{Reason: "pool_unavailable"}) {
		t.Fatal(lost)
	}
}

func TestRejectAmbiguousStops(t *testing.T) {
	for _, data := range []message{
		{"confirmed": 1}, {"confirmed": true, "pool_instance_id": "other"}, {"confirmed": false, "reason": "not_started"},
		{"confirmed": true, "pool_instance_id": "p", "turn_id": "t"}, {"confirmed": false, "extra": 1}, {"confirmed": true, "bad": make(chan int)},
	} {
		if p := verifyStop(data, runner.PoolBinding{PoolInstanceID: "p"}, nil); p.Confirmed || p.Reason == "" {
			t.Errorf("%v accepted as %v", data, p)
		}
	}
}

func TestReleaseAndObservation(t *testing.T) {
	r := withPeer(t, func(message) message { return poolStatus() })
	if r.poolReleased("other") {
		t.Fatal("missing lock is not exit evidence")
	}
	lock, err := r.tryLock(transport.Lock, true)
	must(t, err)
	if r.poolReleased("pool") || !r.poolReleased("other") {
		t.Fatal("pool generation")
	}
	must(t, lock.Close())
	if r.poolReleased("pool") {
		t.Fatal("app hold missing")
	}
	if drained, err := r.DrainPool(1); err != nil || !drained || !r.poolReleased("pool") {
		t.Fatal("drain", err)
	}
	p := processes{}
	if err := p.observe(message{"running": true}); err == nil {
		t.Fatal("invalid pid")
	}
	must(t, p.observe(message{"stopping": true, "pid": os.Getpid()}))
	if p.gone() {
		t.Fatal("live process forgotten")
	}
	if !pollBefore(time.Now().Add(time.Second)) || pollBefore(time.Now().Add(-time.Second)) {
		t.Fatal("poll failed")
	}
}

func TestDrainExcludesLaunch(t *testing.T) {
	r := local(t, options(t))
	ran := false
	reject := errors.New("swap failed")
	swap := func() error {
		ran = true
		lock, err := r.tryLock(transport.LaunchLock, false)
		if lock != nil || err != nil {
			t.Fatal("swap outside launch lock")
		}
		return reject
	}
	if err := r.DrainUnderLaunchLock(swap, 1); !errors.Is(err, reject) || !ran {
		t.Fatal(err)
	}
	ran = false
	if err := r.DrainUnderLaunchLock(swap, 0); err == nil || ran {
		t.Fatal("expired swap")
	}
	gate, err := r.tryLock(transport.LaunchLock, true)
	must(t, err)
	if err := r.DrainUnderLaunchLock(swap, 0); err == nil || ran {
		t.Fatal("busy gate")
	}
	must(t, gate.Close())
	must(t, os.Chmod(gate.Name(), 0644))
	if err := r.DrainUnderLaunchLock(swap, 1); err == nil || ran {
		t.Fatal("insecure gate")
	}
	r.options.ConfigDir = gate.Name()
	if err := r.DrainUnderLaunchLock(swap, 1); err == nil || ran {
		t.Fatal("not a directory")
	}
}

func TestDrainWaitsForOldProcess(t *testing.T) {
	r := withPeer(t, func(req message) message {
		if req["action"] == "stop" {
			return message{"stopping": true, "pid": os.Getpid()}
		}
		return message{"running": true}
	})
	lock, err := r.tryLock(transport.Lock, true)
	must(t, err)
	if r.drainUntil(time.Now().Add(time.Second)) {
		t.Fatal("unconfirmed process")
	}
	must(t, lock.Close())
	lock, err = r.tryLock(transport.Lock, false)
	must(t, err)
	if r.drainUntil(time.Now()) {
		t.Fatal("busy drain")
	}
	must(t, lock.Close())
	var held *os.File
	r = withPeer(t, func(req message) message {
		held.Close()
		return message{"stopping": true, "pid": os.Getpid()}
	})
	held, err = r.tryLock(transport.Lock, true)
	must(t, err)
	if r.drainUntil(time.Now().Add(250 * time.Millisecond)) {
		t.Fatal("leader still alive")
	}
	if _, err := os.Stat(filepath.Join(r.options.ConfigDir, transport.Lock)); err != nil {
		t.Fatal(err)
	}
}
