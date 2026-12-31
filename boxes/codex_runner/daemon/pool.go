package daemon

import (
	"crypto/rand"
	"encoding/base64"
	"maps"
	"os"
	"reflect"
	"time"

	"bbx-go/boxes/codex_runner/appserver"
	"bbx-go/boxes/codex_runner/protocol"
	"bbx-go/boxes/codex_runner/stops"
	"bbx-go/contracts/ports/runner"
	"bbx-go/vocab"
)

type pool struct {
	*supervisor
	identity             message
	token, observerToken string
}

func token() string {
	var secret [32]byte
	rand.Read(secret[:])
	return base64.RawURLEncoding.EncodeToString(secret[:])
}

func newPool(config string, identity message) *pool {
	p := newSupervisor(config, nil)
	p.child = appserver.NewAppServer(config, p.instance)
	return &pool{p, maps.Clone(identity), token(), token()}
}

func sandbox(policy message) message {
	return message{"cwd": policy["cwd"], "turn_tmp": policy["turn_tmp"]}
}

// Callers hold the pool lock. Only the authenticated control peer may see
// active sandboxes or the daemon's identity.
func (p *pool) status(public bool) message {
	result := p.admission.status(time.Now(), p.rss())
	live := []message{}
	paths := []message{}
	metrics := p.recent
	var newest time.Time
	for _, entry := range p.turns {
		live = append(live, entry.turn.Snapshot(public))
		updated, usage := entry.turn.UsageSnapshot()
		if updated.After(newest) {
			newest, metrics = updated, usage
		}
	}
	result["active_turns"], result["live_turns"] = len(live), live
	result["recent_tok_per_sec"], result["cache_hit_rate"] = metrics["tok_per_sec"], metrics["cache_hit_rate"]
	if !public {
		for pending := range p.pending {
			paths = append(paths, sandbox(pending.sandbox))
		}
		for _, entry := range p.turns {
			policy, _ := entry.turn.Request()["sandbox_policy"].(message)
			paths = append(paths, sandbox(policy))
		}
		maps.Copy(result, p.identity)
		result["pid"], result["pool_instance_id"], result["active_sandboxes"] = os.Getpid(), p.instance, paths
	}
	return result
}

func (p *pool) mismatch(request message) message {
	if expected := request["expected_pool_instance_id"]; expected != nil && expected != p.instance {
		return message{"status": vocab.TempFailureExitCode, "reason": "POOL_BINDING_MISMATCH", "start_unknown": false, "can_retry_salvage": false}
	}
	return nil
}

func parseLease(request message) (leaseKey, *runner.AttemptIdentity, error) {
	lease, generation := request["lease_id"], request["generation"]
	if lease == nil && generation == nil {
		return leaseKey{}, nil, nil
	}
	if !protocol.ValidLease(lease, generation) {
		return leaseKey{}, nil, protocol.PoolProtocolError("Invalid lease binding")
	}
	key := leaseKey{lease.(string), generation.(int)}
	if request["request_id"] == nil || request["budget"] == nil {
		return key, nil, nil
	}
	budget, _ := request["budget"].(message)
	id, err := requestIdentity(message{"request_id": request["request_id"], "attempt_id": budget["attempt_id"]}, key)
	return key, &id, err
}

func (p *pool) busy(key leaseKey, id *runner.AttemptIdentity) (bool, error) {
	switch v := p.bindings[key].(type) {
	case *stoppedTurn:
		if v.matches(id) || !v.canForget(p.config) {
			return true, nil
		}
	case nil:
	default:
		return true, nil
	}
	if id == nil {
		return false, nil
	}
	return stops.HasRecord(p.config, *id)
}

// register checks the pool generation and fences the lease before any
// catalog wait, callback or admission can yield ownership.
func (p *pool) register(identity any, request message) (*pendingTurn, leaseKey, message, error) {
	if result := p.mismatch(request); result != nil {
		return nil, leaseKey{}, result, nil
	}
	if p.stopping || !reflect.DeepEqual(identity, p.identity) {
		return nil, leaseKey{}, message{"status": vocab.TempFailureExitCode, "reason": "pool_draining", "start_unknown": false, "pool_instance_id": p.instance}, nil
	}
	key, id, err := parseLease(request)
	if err != nil {
		return nil, key, nil, err
	}
	if key.id != "" {
		busy, err := p.busy(key, id)
		if err != nil {
			return nil, key, nil, err
		}
		if busy {
			return nil, key, message{"status": 74, "reason": "lease_busy", "start_unknown": false, "pool_instance_id": p.instance}, nil
		}
	}
	policy, ok := request["sandbox_policy"].(message)
	if !ok {
		return nil, key, nil, protocol.PoolProtocolError("Invalid sandbox policy")
	}
	item := &pendingTurn{identity: id, sandbox: policy, revoked: make(chan struct{})}
	p.pending[item] = true
	if key.id != "" {
		p.bindings[key] = item
	}
	return item, key, nil, nil
}

func (p *pool) unregister(item *pendingTurn, key leaseKey, result message) {
	delete(p.pending, item)
	if p.bindings[key] == item {
		delete(p.bindings, key)
	}
	if pending, ok := p.bindings[key].(*unstartedTurn); ok && result != nil {
		pending.markUnconfirmed(p.config, result)
	}
	p.notify()
}
