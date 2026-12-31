package daemon

import (
	"context"
	"log"
	"reflect"
	"sync"
	"time"

	"bbx-go/boxes/codex_runner/protocol"
	"bbx-go/boxes/codex_runner/stops"
	"bbx-go/contracts/policies/modelpolicy"
	"bbx-go/contracts/ports/runner"
	"bbx-go/vocab"
)

type leaseKey struct {
	id         string
	generation int
}

type pendingTurn struct {
	slot         *slot
	identity     *runner.AttemptIdentity
	sandbox      message
	revoked      chan struct{}
	reason, pool string
	wait         any
}

type unstartedTurn struct {
	identity runner.AttemptIdentity
	pool     string
}

type stoppedTurn struct {
	binding          runner.PoolBinding
	request, attempt string
}

func (s stoppedTurn) matches(id *runner.AttemptIdentity) bool {
	return id != nil && s.request == id.RequestID && s.attempt == id.AttemptID
}
func (s stoppedTurn) canForget(config string) bool {
	return s.request == "" || s.attempt == "" || stops.ReadStop(config, s.request, s.attempt, s.binding, nil).Confirmed
}

type boundTurn interface {
	Binding() runner.PoolBinding
	Request() message
	AttemptID() string
	FinalSettled() <-chan struct{}
}

type activeTurn struct {
	boundTurn
	cancel context.CancelFunc
}

// The same mutex covers slot ownership, bindings and admission. No deferred
// network operation holds it while waiting on a turn to settle.
type leases struct {
	sync.Mutex
	admission
	config, instance string
	bindings         map[leaseKey]any
	pending          map[*pendingTurn]bool
	changed          chan struct{}
	detachTimeout    time.Duration
}

func newLeases(config, instance string) *leases {
	policy := modelpolicy.Default()
	return &leases{admission: newAdmission(policy.Pool), config: config, instance: instance,
		bindings: map[leaseKey]any{}, pending: map[*pendingTurn]bool{}, changed: make(chan struct{}, 1),
		detachTimeout: time.Duration(policy.Timeouts["detach_sec"] * float64(time.Second))}
}

func (p *leases) notify() {
	select {
	case p.changed <- struct{}{}:
	default:
	}
}

func (p *leases) drain() {
	if p.phase == open {
		p.phase = draining
		p.notify()
	}
}

func (p *leases) persist(entry *unstartedTurn) runner.StopConfirmation {
	id := entry.identity
	key := leaseKey{id.LeaseID, id.Generation}
	retry := p.bindings[key] == entry
	p.bindings[key] = entry
	proof, err := stops.RecordUnstarted(p.config, id, entry.pool)
	if err == nil {
		err = stops.RemoveStart(p.config, id)
	}
	if err != nil {
		log.Printf("Cannot persist unstarted attempt %s: %v", id.AttemptID, err)
		if !retry {
			p.drain()
		}
		return unconfirmed("stop_unconfirmed")
	}
	delete(p.bindings, key)
	return proof
}

func (u *unstartedTurn) markUnconfirmed(config string, result message) {
	result["start_unknown"], result["stop_unconfirmed"], result["can_retry_salvage"] = true, true, false
	found, err := stops.HasRecord(config, u.identity)
	if err != nil {
		log.Printf("Cannot check evidence for attempt %s: %v", u.identity.AttemptID, err)
	}
	if !found {
		result["pool_instance_id"] = nil
	}
}

func (p *leases) withdraw(item *pendingTurn, reason string) runner.StopConfirmation {
	if item.slot != nil {
		if _, ok := p.slots[item.slot]; ok {
			item.wait = item.slot.waitMS
		} else {
			item.wait = item.slot.elapsed(time.Now())
		}
		p.release(item.slot)
	}
	item.reason, item.pool = reason, p.instance
	close(item.revoked)
	p.notify()
	if item.identity == nil {
		return unconfirmed("binding_unknown")
	}
	return p.persist(&unstartedTurn{*item.identity, p.instance})
}

func (p *leases) stop(reason string) {
	p.stopping = true
	for item := range p.pending {
		if item.reason == "" {
			p.withdraw(item, reason)
		}
	}
	p.notify()
}

func (p *leases) pendingResult(item *pendingTurn, disconnected, readerClosed bool) message {
	if item.reason == "" {
		switch {
		case disconnected:
			p.withdraw(item, "turn_cancelled")
		case p.stopping:
			p.withdraw(item, "pool_draining")
		case p.phase == open && readerClosed:
			p.withdraw(item, "app_server_error")
		default:
			return nil
		}
	}
	status := vocab.TempFailureExitCode
	if item.reason == "turn_cancelled" {
		status = 130
	}
	return message{"status": status, "reason": item.reason, "started_attempt_ids": []string{}, "pool_instance_id": item.pool,
		"metrics": message{"queue_wait_ms": item.wait}, "start_unknown": false}
}

func unconfirmed(reason string) runner.StopConfirmation {
	return runner.StopConfirmation{Reason: reason}
}

func requestIdentity(request message, key leaseKey) (runner.AttemptIdentity, error) {
	req, _ := request["request_id"].(string)
	attempt, _ := request["attempt_id"].(string)
	return runner.NewAttemptIdentity(req, attempt, key.id, key.generation)
}

func (p *leases) control(ctx context.Context, request message) runner.StopConfirmation {
	p.Lock()
	defer p.Unlock()
	mismatch := unconfirmed("binding_mismatch")
	if !protocol.ValidLease(request["lease_id"], request["generation"]) {
		return mismatch
	}
	key := leaseKey{request["lease_id"].(string), request["generation"].(int)}
	var id *runner.AttemptIdentity
	_, req := request["request_id"]
	_, attempt := request["attempt_id"]
	if req || attempt {
		parsed, err := requestIdentity(request, key)
		if err != nil {
			return mismatch
		}
		id = &parsed
	}
	entry := p.bindings[key]
	canWithdraw := request["action"] == "interrupt" && id != nil && request["thread_id"] == nil && request["turn_id"] == nil
	allowFence := request["allow_unstarted_fence"] == true
	if old, ok := entry.(*stoppedTurn); canWithdraw && allowFence && ok && !old.matches(id) && old.canForget(p.config) {
		entry = nil
	}
	pool := request["pool_instance_id"]
	_, stopped := entry.(*stoppedTurn)
	if pool == nil && (!canWithdraw || stopped) {
		return mismatch
	}
	switch v := entry.(type) {
	case *activeTurn:
		reqID, _ := v.Request()["request_id"].(string)
		return p.controlBound(ctx, request, stoppedTurn{v.Binding(), reqID, v.AttemptID()}, v, id, canWithdraw)
	case *stoppedTurn:
		return p.controlBound(ctx, request, *v, nil, id, canWithdraw)
	}
	expected := p.instance
	if u, ok := entry.(*unstartedTurn); ok {
		expected = u.pool
	}
	if pool != nil && pool != expected || !canWithdraw {
		return mismatch
	}
	return p.controlUnstarted(entry, *id, allowFence)
}

func (p *leases) controlUnstarted(entry any, id runner.AttemptIdentity, allowFence bool) runner.StopConfirmation {
	if entry == nil {
		if !allowFence {
			return unconfirmed("binding_unknown")
		}
		if found, err := stops.HasRecord(p.config, id); err != nil || found {
			return unconfirmed("binding_unknown")
		}
		return p.persist(&unstartedTurn{id, p.instance})
	}
	if u, ok := entry.(*unstartedTurn); ok {
		if u.identity != id {
			return unconfirmed("binding_mismatch")
		}
		return p.persist(u)
	}
	item := entry.(*pendingTurn)
	if item.identity == nil || *item.identity != id || item.reason != "" {
		return unconfirmed("binding_mismatch")
	}
	return p.withdraw(item, "turn_cancelled")
}

func (p *leases) controlBound(ctx context.Context, request message, entry stoppedTurn, active *activeTurn, id *runner.AttemptIdentity, canWithdraw bool) runner.StopConfirmation {
	b := entry.binding
	if request["pool_instance_id"] != nil && request["pool_instance_id"] != b.PoolInstanceID ||
		request["thread_id"] != nil && request["thread_id"] != nullable(b.ThreadID) ||
		request["turn_id"] != nil && request["turn_id"] != nullable(b.TurnID) || id != nil && !entry.matches(id) {
		return unconfirmed("binding_mismatch")
	}
	if active != nil && request["action"] == "interrupt" {
		if b.TurnID == nil && !canWithdraw {
			return unconfirmed("binding_unknown")
		}
		return p.interrupt(ctx, active, id)
	}
	return p.confirm(b, id)
}

func (p *leases) interrupt(ctx context.Context, turn *activeTurn, id *runner.AttemptIdentity) runner.StopConfirmation {
	turn.cancel()
	timeout, cancel := context.WithTimeout(ctx, p.detachTimeout)
	defer cancel()
	p.Unlock()
	select {
	case <-turn.FinalSettled():
		p.Lock()
	case <-timeout.Done():
		p.Lock()
		return unconfirmed("stop_unconfirmed")
	}
	binding := turn.Binding()
	entry := p.bindings[leaseKey{binding.LeaseID, binding.Generation}]
	if _, ok := entry.(*unstartedTurn); ok {
		return unconfirmed("stop_unconfirmed")
	}
	if id != nil && (binding.TurnID == nil || entry == nil) {
		if binding.TurnID == nil {
			binding.ThreadID = nil
		}
		return stops.ReadStop(p.config, id.RequestID, id.AttemptID, binding, nil)
	}
	return p.confirm(binding, id)
}

func (p *leases) confirm(binding runner.PoolBinding, id *runner.AttemptIdentity) runner.StopConfirmation {
	if binding.ThreadID == nil || binding.TurnID == nil {
		return unconfirmed("binding_unknown")
	}
	entry, ok := p.bindings[leaseKey{binding.LeaseID, binding.Generation}].(*stoppedTurn)
	confirmed := ok && reflect.DeepEqual(entry.binding, binding) && (id == nil || entry.matches(id))
	reason := "stop_unconfirmed"
	if confirmed {
		reason = "stopped"
	}
	return runner.StopConfirmation{Confirmed: confirmed, Reason: reason, PoolInstanceID: &binding.PoolInstanceID, ThreadID: binding.ThreadID, TurnID: binding.TurnID}
}

func (p *leases) forgetPersisted() {
	for k, entry := range p.bindings {
		switch v := entry.(type) {
		case *unstartedTurn:
			p.persist(v)
		case *stoppedTurn:
			if v.canForget(p.config) {
				delete(p.bindings, k)
			}
		}
	}
}
