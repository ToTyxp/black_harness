package daemon

import (
	"context"
	"maps"
	"os"
	"path/filepath"
	"runtime"
	"time"

	"bbx-go/boxes/codex_runner/protocol"
	"bbx-go/boxes/codex_runner/turn"
	"bbx-go/vocab"
)

func (b *broker) runTurn(ctx context.Context, req message, c *turnConnection) error {
	request, ok := req["turn"].(message)
	if !ok {
		return protocol.PoolProtocolError("Invalid turn")
	}
	b.Lock()
	item, key, result, err := b.register(req["identity"], request)
	b.Unlock()
	if err != nil {
		return err
	}
	if item != nil {
		go c.receive()
		result, err = b.dispatch(ctx, request, c, item, key)
		b.Lock()
		if b.pending[item] && item.slot != nil {
			b.release(item.slot)
		}
		b.unregister(item, key, result)
		b.Unlock()
	}
	if err != nil || result == nil {
		return err
	}
	return sendResult(ctx, c, result)
}
func sendResult(ctx context.Context, c *turnConnection, result message) error {
	frame, err := protocol.ResultFrame(result)
	if err != nil {
		return err
	}
	return c.send(ctx, frame)
}

// Cancel only this request's wait; the catalog owns the shared refresh.
func (b *broker) waitCatalog(ctx context.Context, request message, c *turnConnection, item *pendingTurn) {
	b.Lock()
	if b.phase != open {
		b.Unlock()
		return
	}
	source := b.catalog
	_, fallback := source.Snapshot()
	model := b.effectiveModel(request, fallback)
	b.Unlock()
	wait, cancel := context.WithCancel(ctx)
	defer cancel()
	go func() {
		select {
		case <-c.done:
		case <-item.revoked:
		case <-wait.Done():
		}
		cancel()
	}()
	_ = source.EnsureModelCatalog(wait, model)
}

func (b *broker) pendingReply(ctx context.Context, c *turnConnection, item *pendingTurn) message {
	return b.pendingResult(item, closed(c.done) || ctx.Err() != nil, closed(b.child.Done()))
}

func (b *broker) dispatch(ctx context.Context, request message, c *turnConnection, item *pendingTurn, key leaseKey) (message, error) {
	b.waitCatalog(ctx, request, c, item)
	b.Lock()
	if reply := b.pendingReply(ctx, c, item); reply != nil {
		b.Unlock()
		return reply, nil
	}
	item.slot = b.queue(item.sandbox["role"] == "worker", time.Now())
	b.admit(time.Now(), b.rss(), closed(b.child.Done()))
	b.Unlock()
	select {
	case <-item.slot.ready:
		// Give the reader a chance to observe EOF even on an immediate grant.
		runtime.Gosched()
	case <-item.revoked:
	case <-c.done:
	case <-ctx.Done():
	}
	b.Lock()
	x, reply, err := b.activate(ctx, request, c, item, key)
	b.Unlock()
	if x == nil {
		return reply, err
	}
	return b.execute(x, c), nil
}

func createTemporary(path string) error {
	if path == "" {
		return nil
	}
	if err := os.MkdirAll(filepath.Dir(path), 0700); err != nil {
		return err
	}
	return os.Mkdir(path, 0700)
}

type reservation struct {
	broker     *broker
	connection *turnConnection
	owner      *turn.Turn
}

func (r *reservation) reserve(ctx context.Context, previous string) (*string, error) {
	return r.broker.reserve(ctx, r.connection, r.owner, previous)
}
func (b *broker) newTurn(request message, c *turnConnection) (*turn.Turn, error) {
	opts := b.turnOptions(request, c)
	r := reservation{broker: b, connection: c}
	opts.ReserveAttempt = r.reserve
	var err error
	r.owner, err = turn.New(b.child.(turn.RPC), request, opts)
	return r.owner, err
}

func (b *broker) activate(ctx context.Context, request message, c *turnConnection, item *pendingTurn, key leaseKey) (*activated, message, error) {
	if reply := b.pendingReply(ctx, c, item); reply != nil {
		return nil, reply, nil
	}
	// A replacement can take over the pool while this request waits for a slot.
	if mismatch := b.mismatch(request); mismatch != nil {
		return nil, mismatch, nil
	}
	tr, err := b.newTurn(request, c)
	if err != nil {
		return nil, nil, err
	}
	tr.QueueWait(item.slot.waitMS)
	if budgetDeadlineExpired(tr.Budget(), time.Now()) {
		b.withdraw(item, "turn_cancelled")
		return nil, tr.Result(64, "budget_rejected", "Invalid or expired budget deadline"), nil
	}
	temporary, _ := item.sandbox["turn_tmp"].(string)
	if err := createTemporary(temporary); err != nil {
		b.withdraw(item, "turn_cancelled")
		return nil, tr.Result(vocab.TempFailureExitCode, "turn_tmp_unavailable", err.Error()), nil
	}
	running, cancel := context.WithCancel(ctx)
	bound := &activeTurn{tr, cancel}
	x := &execution{turn: tr, active: bound, slot: item.slot, temporary: temporary}
	b.turns = append(b.turns, x)
	delete(b.pending, item)
	b.pressure(time.Now())
	if key.id != "" {
		b.bindings[key] = bound
	}
	return &activated{x, running}, nil, nil
}

type activated struct {
	*execution
	ctx context.Context
}

func (b *broker) execute(x *activated, c *turnConnection) message {
	tr := x.turn.(*turn.Turn)
	done := make(chan struct{})
	var reply message
	go func() { reply = tr.Run(x.ctx); close(done) }()
	reader := b.child.Done()
	select {
	case <-done:
	case <-x.ctx.Done():
	case <-c.done:
	case <-reader:
	}
	deadline := time.Now().Add(b.detachTimeout)
	completed := closed(done)
	interrupted := x.ctx.Err() != nil
	x.active.cancel()
	<-done
	switch {
	case closed(reader):
		b.Lock()
		b.stopApp()
		b.Unlock()
		reply = tr.Result(vocab.TempFailureExitCode, "app_server_error", "Codex app-server closed its stream")
	case interrupted:
		reply = tr.Result(130, "turn_interrupted", "")
	case completed:
		b.rememberUsage(tr, reply)
	case c.canceled:
		reply = tr.Result(130, "turn_cancelled", "")
	default:
		reply = nil
	}
	b.finalize(x.execution, reply, deadline)
	return reply
}

func (b *broker) rememberUsage(tr managedTurn, reply message) {
	if updated, _ := tr.UsageSnapshot(); !updated.IsZero() {
		b.Lock()
		metrics, _ := reply["metrics"].(message)
		b.recent = maps.Clone(metrics)
		b.Unlock()
	}
}
