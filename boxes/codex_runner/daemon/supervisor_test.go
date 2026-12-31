package daemon

import (
	"context"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"testing"
	"time"

	"bbx-go/boxes/codex_runner/catalog"
	"bbx-go/boxes/codex_runner/stops"
	"bbx-go/contracts/ports/runner"
	"bbx-go/vocab"
)

type testChild struct {
	done    chan struct{}
	success bool
}

func (*testChild) PID() int                          { return os.Getpid() }
func (c *testChild) Done() <-chan struct{}           { return c.done }
func (c *testChild) Close(context.Context) bool      { return c.success }
func (c *testChild) WaitExited(context.Context) bool { return c.success }
func newTestSupervisor(t *testing.T) (*supervisor, *testChild) {
	t.Helper()
	child := &testChild{make(chan struct{}), true}
	p := newSupervisor(t.TempDir(), child)
	p.instance = "pool"
	p.catalog = catalog.New(nil, nil)
	return p, child
}

type simulated struct {
	*boundSample
	prepared                             *runner.PoolBinding
	exited, unknown, startCall, canceled bool
	started                              []string
	detach                               func(context.Context) error
}

func (m *simulated) Prepared() *runner.PoolBinding       { return m.prepared }
func (m *simulated) StartedAttemptIDs() []string         { return m.started }
func (m *simulated) StartUnknown() bool                  { return m.unknown }
func (m *simulated) SetStartUnknown(b bool)              { m.unknown = b }
func (m *simulated) PoolExited() bool                    { return m.exited }
func (m *simulated) SetPoolExited(b bool)                { m.exited = b }
func (m *simulated) HasStartCall() bool                  { return m.startCall }
func (m *simulated) CancelStart()                        { m.canceled = true }
func (m *simulated) MarkSettled()                        { close(m.settled) }
func (m *simulated) Detach(ctx context.Context) error    { return m.detach(ctx) }
func (m *simulated) Snapshot(bool) message               { return message{"role": "worker"} }
func (m *simulated) UsageSnapshot() (time.Time, message) { return time.Time{}, nil }
func managed(p *supervisor) (*simulated, *execution) {
	m := &simulated{boundSample: testBound(), detach: func(context.Context) error { return nil }}
	x := &execution{turn: m, active: &activeTurn{m, func() {}}, slot: p.queue(true, time.Now())}
	p.turns = append(p.turns, x)
	p.admit(time.Now(), nil, false)
	p.bindings[leaseKey{"l", 1}] = x.active
	return m, x
}

func TestSupervisorContract(t *testing.T) {
	raw, err := os.ReadFile("../../../tests/fixtures/supervisor.json")
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Cases []struct {
			MaxTurns   int `json:"max_turns"`
			MaxWorkers int `json:"max_workers"`
			Initial    string
			Pending    string `json:"pending_detach"`
			AfterStop  string `json:"after_stop"`
		}
	}
	if err := json.Unmarshal(raw, &fixture); err != nil || len(fixture.Cases) == 0 {
		t.Fatal(err)
	}
	for _, tc := range fixture.Cases {
		p, _ := newTestSupervisor(t)
		p.limits.MaxActiveTurns, p.limits.MaxActiveWorkerTurns = tc.MaxTurns, tc.MaxWorkers
		if p.phase != tc.Initial || p.stopping {
			t.Fatal("wrong initial state")
		}
		_, x := managed(p)
		sibling := &execution{turn: &simulated{boundSample: testBound()}}
		p.turns = append(p.turns, sibling)
		p.detaching[x] = &background{done: make(chan struct{}), since: time.Now()}
		if err := p.supervise(nil); err != nil || p.phase != tc.Pending || p.stopping {
			t.Fatal("sibling must not be reaped", err)
		}
		p.stop("pool_draining")
		if p.phase != tc.AfterStop || !p.stopping {
			t.Fatal(p.phase)
		}
	}
}
func TestStopRetention(t *testing.T) {
	p, _ := newTestSupervisor(t)
	m, x := managed(p)
	x.temporary = t.TempDir()
	m.detach = func(ctx context.Context) error { <-ctx.Done(); return ctx.Err() }
	m.binding.TurnID = nil
	result := message{"status": 0, "metrics": message{}}
	p.finalize(x, result, time.Now().Add(-time.Second))
	if result["status"] != vocab.TempFailureExitCode || result["stop_unconfirmed"] != true || result["metrics"].(message)["turn_tmp_retained"] != true || len(p.slots) != 1 {
		t.Fatal(result)
	}
	if found, err := stops.HasRecord(p.config, testIdentity()); err != nil || !found {
		t.Fatal("missing fence", found, err)
	}
	p.stop("pool_draining")
	if err := p.supervise(nil); err != nil {
		t.Fatal(err)
	}
	if len(p.slots) != 0 || len(p.turns) != 0 || !m.canceled || !closed(m.settled) {
		t.Fatal("did not settle after reaping")
	}
	if _, err := os.Stat(x.temporary); !os.IsNotExist(err) {
		t.Fatal("temporary not removed", err)
	}
	if !stops.ReadStop(p.config, "r", "a", runner.PoolBinding{LeaseID: "l", Generation: 1}, nil).ProvesUnstarted(testIdentity()) {
		t.Fatal("missing durable unstarted proof")
	}
}
func TestDetachSettles(t *testing.T) {
	p, _ := newTestSupervisor(t)
	m, x := managed(p)
	m.prepared = &m.binding
	result := message{"status": 0, "metrics": message{}}
	p.finalize(x, result, time.Now().Add(p.detachTimeout))
	if !closed(m.settled) || result["status"] != 0 || !p.confirm(m.binding, nil).Confirmed {
		t.Fatal(result)
	}
	p, _ = newTestSupervisor(t)
	m, x = managed(p)
	m.binding.LeaseID = ""
	m.started = []string{"a"}
	if err := p.recordStop(m); err != nil {
		t.Fatal(err)
	}
	p.finalize(x, nil, time.Now().Add(p.detachTimeout))
	if !closed(m.settled) {
		t.Fatal("unleased turn retained")
	}
}
func TestReplaceAfterReap(t *testing.T) {
	p, _ := newTestSupervisor(t)
	m, x := managed(p)
	m.detach = func(context.Context) error { return errors.New("no evidence") }
	p.limits.MaxActiveTurns = 1
	p.finalize(x, nil, time.Now().Add(p.detachTimeout))
	if p.phase != draining {
		t.Fatal(p.phase)
	}
	placeholder := p.queue(false, time.Now())
	if err := p.supervise(func() error { return nil }); err != nil || p.phase != open || p.instance == "pool" || !granted(placeholder) {
		t.Fatal(err, p.phase)
	}
	p.release(placeholder)
	_ = p.queue(true, time.Now())
	if err := p.supervise(nil); err != nil || len(p.slots) != 1 {
		t.Fatal("poll failed")
	}
	p, _ = newTestSupervisor(t)
	p.drain()
	if err := p.supervise(func() error { return errors.New("startup failed") }); err == nil || !p.stopping {
		t.Fatal("startup failure not observed")
	}
	p, c := newTestSupervisor(t)
	p.drain()
	if err := p.supervise(func() error { close(c.done); return nil }); err == nil || !p.stopping {
		t.Fatal("dead reader reopened")
	}
	p, c = newTestSupervisor(t)
	c.success = false
	p.drain()
	if err := p.supervise(nil); err == nil || p.phase != reaping {
		t.Fatal("reopened unconfirmed child", err)
	}
}
func TestAppExitAndLateCleanup(t *testing.T) {
	p, c := newTestSupervisor(t)
	m, x := managed(p)
	m.startCall = true
	close(c.done)
	result := message{"status": 0, "metrics": message{}}
	p.finalize(x, result, time.Now().Add(p.detachTimeout))
	if !m.exited || !m.unknown || result["reason"] != "app_server_error" || result["can_retry_salvage"] != false {
		t.Fatal(result)
	}
	p, _ = newTestSupervisor(t)
	m, x = managed(p)
	finish := make(chan struct{})
	m.detach = func(context.Context) error { <-finish; return nil }
	p.finalize(x, nil, time.Now().Add(-time.Second))
	close(finish)
	<-p.detaching[x].done
	if err := p.supervise(nil); err != nil || !closed(m.settled) || len(p.slots) != 0 {
		t.Fatal("late detach not collected")
	}
}
func TestDurabilityErrorsDrain(t *testing.T) {
	p, _ := newTestSupervisor(t)
	m, x := managed(p)
	m.binding.Generation = 0
	p.settled(x, nil)
	if p.phase != draining {
		t.Fatal("failed persistence must drain")
	}
	p, _ = newTestSupervisor(t)
	m, x = managed(p)
	m.binding.TurnID = nil
	if err := os.WriteFile(filepath.Join(p.config, "turn-starts"), nil, 0600); err != nil {
		t.Fatal(err)
	}
	m.detach = func(context.Context) error { return errors.New("unconfirmed") }
	result := message{"status": vocab.TurnTimeoutExitCode, "metrics": message{}}
	p.finalize(x, result, time.Now().Add(p.detachTimeout))
	if p.phase != draining || result["start_unknown"] != true {
		t.Fatal(result)
	}
}

type withoutRequest struct{ *simulated }

func (*withoutRequest) Request() message { return message{} }
func TestUntrackedCleanup(t *testing.T) {
	p, _ := newTestSupervisor(t)
	m, x := managed(p)
	if err := p.recordStop(&withoutRequest{m}); err != nil {
		t.Fatal(err)
	}
	blocker := filepath.Join(p.config, "file")
	if err := os.WriteFile(blocker, nil, 0600); err != nil {
		t.Fatal(err)
	}
	x.temporary = filepath.Join(blocker, "child")
	data := message{"metrics": message{}}
	p.settled(x, data)
	if data["metrics"].(message)["turn_tmp_retained"] != true {
		t.Fatal(data)
	}
	done := make(chan struct{})
	close(done)
	p.shutdown = &background{done: done, stopped: false}
	if err := p.waitShutdown(); err != nil {
		t.Fatal(err)
	}
}
