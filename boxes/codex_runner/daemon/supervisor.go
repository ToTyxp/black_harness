package daemon

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"errors"
	"log"
	"os"
	"slices"
	"time"

	"bbx-go/boxes/codex_runner/catalog"
	"bbx-go/boxes/codex_runner/defaults"
	"bbx-go/boxes/codex_runner/stops"
	"bbx-go/contracts/policies/modelpolicy"
	"bbx-go/contracts/ports/runner"
	"bbx-go/contracts/primitives/atomicio"
	"bbx-go/vocab"
)

type managedTurn interface {
	boundTurn
	Prepared() *runner.PoolBinding
	StartedAttemptIDs() []string
	StartUnknown() bool
	SetStartUnknown(bool)
	PoolExited() bool
	SetPoolExited(bool)
	HasStartCall() bool
	CancelStart()
	MarkSettled()
	Detach(context.Context) error
	Snapshot(public bool) message
	UsageSnapshot() (time.Time, message)
}

type appProcess interface {
	PID() int
	Done() <-chan struct{}
	Close(context.Context) bool
	WaitExited(context.Context) bool
}

type execution struct {
	turn      managedTurn
	active    *activeTurn
	slot      *slot
	temporary string
}

type background struct {
	cancel  context.CancelFunc
	since   time.Time
	done    chan struct{}
	stopped bool
}

type supervisor struct {
	*leases
	child        appProcess
	catalog      *catalog.PoolCatalog
	turns        []*execution
	detaching    map[*execution]*background
	shutdown     *background
	stalled      time.Duration
	lastFinished time.Time
	recent       message
}

func instanceID() string {
	var id [16]byte
	rand.Read(id[:])
	return hex.EncodeToString(id[:])
}

func newSupervisor(config string, child appProcess) *supervisor {
	return &supervisor{
		leases: newLeases(config, instanceID()), child: child, detaching: map[*execution]*background{},
		stalled: time.Duration(modelpolicy.Default().Timeouts["stalled_detach_sec"] * float64(time.Second)), lastFinished: time.Now(),
	}
}

func closed(done <-chan struct{}) bool {
	select {
	case <-done:
		return true
	default:
		return false
	}
}

func (p *supervisor) rss() *int { return poolRSS(os.Getpid(), p.child.PID()) }

func unstarted(t managedTurn) *unstartedTurn {
	b := t.Binding()
	attempt := t.AttemptID()
	req, _ := t.Request()["request_id"].(string)
	if b.TurnID != nil || t.StartUnknown() || attempt == "" || slices.Contains(t.StartedAttemptIDs(), attempt) || req == "" || b.LeaseID == "" {
		return nil
	}
	return &unstartedTurn{runner.AttemptIdentity{RequestID: req, AttemptID: attempt, LeaseID: b.LeaseID, Generation: b.Generation}, b.PoolInstanceID}
}

func (p *supervisor) recordStop(t managedTurn) error {
	b := t.Binding()
	if b.LeaseID == "" {
		return nil
	}
	if prepared := t.Prepared(); prepared != nil {
		b = *prepared
	}
	req, _ := t.Request()["request_id"].(string)
	attempt := t.AttemptID()
	p.bindings[leaseKey{b.LeaseID, b.Generation}] = &stoppedTurn{b, req, attempt}
	if req == "" || attempt == "" {
		return nil
	}
	if err := stops.RecordStop(p.config, req, attempt, b); err != nil {
		return err
	}
	return stops.RemoveStart(p.config, runner.AttemptIdentity{RequestID: req, AttemptID: attempt, LeaseID: b.LeaseID, Generation: b.Generation})
}

func updateTurnResult(t managedTurn, result message, stopped bool) {
	b := t.Binding()
	exited := t.PoolExited()
	result["turn_id"] = nullable(b.TurnID)
	result["started_attempt_ids"] = append([]string{}, t.StartedAttemptIDs()...)
	result["start_unknown"] = exited || t.StartUnknown()
	result["pool_exited"] = exited
	result["stop_unconfirmed"] = !stopped
	if result["status"] == 0 {
		if !stopped {
			result["status"], result["reason"] = vocab.TempFailureExitCode, "stop_unconfirmed"
		} else if exited {
			result["status"], result["reason"] = vocab.TempFailureExitCode, "app_server_error"
		}
	}
	if result["status"] == vocab.TempFailureExitCode || result["status"] == vocab.TurnTimeoutExitCode {
		result["can_retry_salvage"] = stopped && !(exited && b.LeaseID != "")
	}
}

func retainTemporary(result message) {
	if result != nil {
		result["metrics"].(message)["turn_tmp_retained"] = true
	}
}

func (p *supervisor) settled(x *execution, result message) {
	t := x.turn
	b := t.Binding()
	if entry := unstarted(t); entry != nil {
		p.persist(entry)
	} else if b.TurnID != nil || t.Prepared() != nil {
		if err := p.recordStop(t); err != nil {
			log.Printf("Cannot persist stop for attempt %s: %v", t.AttemptID(), err)
			p.drain()
		}
	}
	key := leaseKey{b.LeaseID, b.Generation}
	entry := p.bindings[key]
	_, stopped := entry.(*stoppedTurn)
	if entry == x.active || t.PoolExited() && stopped {
		delete(p.bindings, key)
	}
	if x.temporary != "" && atomicio.RemoveTreeOwned(x.temporary) != nil {
		retainTemporary(result)
	}
	p.turns = slices.DeleteFunc(p.turns, func(turn *execution) bool { return turn == x })
	t.MarkSettled()
	p.lastFinished = time.Now()
	p.notify()
}

func (p *supervisor) retain(x *execution, job *background, result message) {
	p.detaching[x] = job
	p.pressure(time.Now())
	p.notify()
	if x.temporary != "" {
		retainTemporary(result)
	}
	t := x.turn
	entry := unstarted(t)
	if t.Prepared() != nil || t.HasStartCall() || entry == nil {
		return
	}
	if err := stops.RecordDetachingUnstarted(p.config, entry.identity, entry.pool, p.child.PID()); err != nil {
		log.Printf("Cannot fence detaching attempt %s: %v", entry.identity.AttemptID, err)
		p.drain()
		if result != nil {
			entry.markUnconfirmed(p.config, result)
		}
	}
}

func (p *supervisor) pressure(now time.Time) {
	if p.phase != open || len(p.detaching) == 0 {
		return
	}
	for _, item := range p.detaching {
		if p.stopping || closed(p.child.Done()) || len(p.slots) >= p.limits.MaxActiveTurns || p.workers() >= p.limits.MaxActiveWorkerTurns || now.Sub(item.since) >= p.stalled {
			p.drain()
			return
		}
	}
}

func (p *supervisor) stopApp() {
	p.stop("app_server_error")
	for _, x := range p.turns {
		x.turn.SetPoolExited(true)
		if x.turn.HasStartCall() {
			x.turn.SetStartUnknown(true)
		}
	}
	p.beginShutdown()
}

func (p *supervisor) beginShutdown() {
	if p.shutdown != nil {
		return
	}
	task := &background{done: make(chan struct{})}
	p.shutdown = task
	child := p.child
	go func() {
		task.stopped = child.Close(context.Background())
		close(task.done)
	}()
}

func waitStop(ctx context.Context, job *background) bool {
	select {
	case <-job.done:
		return job.stopped
	case <-ctx.Done():
		return closed(job.done) && job.stopped
	}
}

// The response deadline does not cancel ownership of an unfinished detach.
func (p *supervisor) finalize(x *execution, result message, deadline time.Time) {
	ctx, cancel := context.WithDeadline(context.Background(), deadline)
	defer cancel()
	detachCtx, end := context.WithCancel(context.Background())
	job := &background{cancel: end, done: make(chan struct{})}
	go func() {
		defer end()
		job.stopped = x.turn.Detach(detachCtx) == nil
		close(job.done)
		p.notify()
	}()
	stopped := waitStop(ctx, job)
	p.Lock()
	if closed(p.child.Done()) {
		p.stopApp()
		shutdown := p.shutdown
		p.Unlock()
		stopped = waitStop(ctx, shutdown)
		if stopped {
			end()
			<-job.done
		}
		p.Lock()
	}
	defer p.Unlock()
	if result != nil {
		updateTurnResult(x.turn, result, stopped)
	}
	if stopped {
		p.settled(x, result)
		p.release(x.slot)
	} else {
		job.since = time.Now()
		p.retain(x, job, result)
	}
}

func (p *supervisor) releaseDetached(x *execution) {
	delete(p.detaching, x)
	p.settled(x, nil)
	p.release(x.slot)
}

func (p *supervisor) waitShutdown() error {
	p.Lock()
	p.beginShutdown()
	task, child := p.shutdown, p.child
	p.Unlock()
	<-task.done
	if task.stopped {
		return nil
	}
	ctx, cancel := context.WithTimeout(context.Background(), defaults.ProcessShutdownTimeout)
	defer cancel()
	if !child.WaitExited(ctx) || !child.Close(context.Background()) {
		return errors.New("App-server exit unconfirmed")
	}
	return nil
}

// The service loop is the sole reaper. It may only replace an app after
// every remaining turn and every reserved slot belongs to an uncertain detach.
func (p *supervisor) supervise(restart func() error) error {
	p.Lock()
	for x, job := range p.detaching {
		if closed(job.done) && job.stopped {
			p.releaseDetached(x)
		}
	}
	p.pressure(time.Now())
	if p.phase == open && len(p.waiting) > 0 {
		p.admit(time.Now(), p.rss(), closed(p.child.Done()))
	}
	if p.phase != draining || len(p.turns) != len(p.detaching) || len(p.slots) != len(p.detaching) {
		p.Unlock()
		return nil
	}
	p.phase = reaping
	refresh := p.catalog
	var jobs []*background
	for _, job := range p.detaching {
		jobs = append(jobs, job)
	}
	p.Unlock()
	refresh.CloseCatalogRefresh()
	for _, job := range jobs {
		job.cancel()
	}
	for _, job := range jobs {
		<-job.done
	}
	if err := p.waitShutdown(); err != nil {
		return err
	}
	p.Lock()
	for x := range p.detaching {
		x.turn.CancelStart()
		p.releaseDetached(x)
	}
	if p.stopping {
		p.Unlock()
		return nil
	}
	p.shutdown = nil
	p.forgetPersisted()
	p.instance = instanceID()
	p.Unlock()
	err := restart()
	p.Lock()
	defer p.Unlock()
	if err == nil && closed(p.child.Done()) {
		err = errors.New("Replacement app-server closed during startup")
	}
	if err != nil {
		p.stop("app_server_error")
		return err
	}
	if !p.stopping {
		p.phase = open
		p.admit(time.Now(), p.rss(), false)
	}
	return nil
}
