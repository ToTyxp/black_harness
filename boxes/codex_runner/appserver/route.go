// Package appserver routes concurrent Codex requests and child turns.
package appserver

import (
	"maps"
	"slices"
	"sync"

	"bbx-go/boxes/codex_runner/protocol"
	"bbx-go/contracts/primitives/jsonstrict"
)

type Message = protocol.Message

func IsTerminal(status any) bool {
	switch status {
	case "completed", "failed", "interrupted", "turn_aborted":
		return true
	}
	return false
}

func present(value any) bool {
	switch v := value.(type) {
	case Message:
		return len(v) != 0
	case []any:
		return len(v) != 0
	case jsonstrict.Object:
		return len(v) != 0
	}
	return value != nil && value != "" && value != false && value != 0 && value != 0.0
}

func ThreadID(params Message) string {
	thread, _ := params["thread"].(Message)
	for _, value := range []any{params["threadId"], params["conversationId"], thread["id"]} {
		if present(value) {
			id, _ := value.(string)
			return id
		}
	}
	return ""
}

func ParentID(params Message) string {
	thread, _ := params["thread"].(Message)
	keys := protocol.ParentKeys()
	for _, key := range keys {
		if parent, _ := thread[key].(string); parent != "" {
			return parent
		}
	}
	source, _ := thread["source"].(Message)
	sub, _ := source["subAgent"].(Message)
	spawns := protocol.SpawnKeys()
	spawn := sub[spawns[0]]
	if !present(spawn) {
		spawn = sub[spawns[1]]
	}
	body, _ := spawn.(Message)
	parent := body[keys[1]]
	if !present(parent) {
		parent = body[keys[0]]
	}
	id, _ := parent.(string)
	return id
}

// Every dispatched input requires its own eligible terminal. When an earlier
// dispatch owns the only usable terminal, follow that owner's alternatives.
func coversDispatches(exclusions []map[string]bool, terminals []string) bool {
	if len(terminals) < len(exclusions) {
		return false
	}
	owner := make(map[string]int)
	for start := range exclusions {
		if !augment(start, exclusions, terminals, owner) {
			return false
		}
	}
	return true
}

func augment(start int, exclusions []map[string]bool, terminals []string, owner map[string]int) bool {
	type edge struct {
		dispatch int
		incoming string
	}
	queue := []edge{{start, ""}}
	previous := map[string]edge{}
	for len(queue) > 0 {
		next := queue[0]
		queue = queue[1:]
		for _, tid := range terminals {
			if _, seen := previous[tid]; seen || exclusions[next.dispatch][tid] {
				continue
			}
			previous[tid] = next
			if prior, ok := owner[tid]; ok {
				queue = append(queue, edge{prior, tid})
				continue
			}
			for free := tid; free != ""; free = previous[free].incoming {
				owner[free] = previous[free].dispatch
			}
			return true
		}
	}
	return false
}

type TurnKey struct{ ThreadID, TurnID string }
type dispatchKey struct{ receiver, sender, itemID string }

type RouteSnapshot struct {
	Active, Completed          map[TurnKey]bool
	Children, Spawned, Pending map[string]bool
	Revision                   int
	Changed                    <-chan struct{}
}

// TurnRoute tracks one root and its descendants. All state returned to a
// waiter is copied under one lock, including the wake-up for the next change.
type TurnRoute struct {
	mu                         sync.Mutex
	active, completed          map[TurnKey]bool
	children, spawned, pending map[string]bool
	exclusions                 map[string][]map[string]bool
	dispatches                 map[dispatchKey]bool
	revision                   int
	changed                    chan struct{}
	queue                      []Message
	detaching                  bool
}

func NewTurnRoute() *TurnRoute {
	return &TurnRoute{
		active: map[TurnKey]bool{}, completed: map[TurnKey]bool{},
		children: map[string]bool{}, spawned: map[string]bool{}, pending: map[string]bool{},
		exclusions: map[string][]map[string]bool{}, dispatches: map[dispatchKey]bool{},
		changed: make(chan struct{}),
	}
}

func (r *TurnRoute) Snapshot() RouteSnapshot {
	r.mu.Lock()
	defer r.mu.Unlock()
	return RouteSnapshot{
		Active: maps.Clone(r.active), Completed: maps.Clone(r.completed),
		Children: maps.Clone(r.children), Spawned: maps.Clone(r.spawned), Pending: maps.Clone(r.pending),
		Revision: r.revision, Changed: r.changed,
	}
}

func (r *TurnRoute) signal() {
	close(r.changed)
	r.changed = make(chan struct{})
}

func (r *TurnRoute) Started(sid, tid string) {
	r.mu.Lock()
	defer r.mu.Unlock()
	key := TurnKey{sid, tid}
	if tid != "" && !r.completed[key] && !r.active[key] {
		r.active[key] = true
		r.revision++
		r.signal()
	}
}

func (r *TurnRoute) Finished(sid, tid string) {
	r.mu.Lock()
	defer r.mu.Unlock()
	key := TurnKey{sid, tid}
	if r.completed[key] {
		return
	}
	delete(r.active, key)
	r.completed[key] = true
	r.rematch(sid)
	r.signal()
}

func (r *TurnRoute) rematch(sid string) {
	if !r.pending[sid] {
		return
	}
	var terminals []string
	for key := range r.completed {
		if key.ThreadID == sid {
			terminals = append(terminals, key.TurnID)
		}
	}
	slices.Sort(terminals)
	if coversDispatches(r.exclusions[sid], terminals) {
		delete(r.pending, sid)
	}
}

func (r *TurnRoute) Dispatched(sid, sender string, item Message) {
	r.mu.Lock()
	defer r.mu.Unlock()
	if id, _ := item["id"].(string); id != "" {
		key := dispatchKey{sid, sender, id}
		if r.dispatches[key] {
			return
		}
		r.dispatches[key] = true
	}
	excluded := map[string]bool{}
	if item["tool"] == "spawnAgent" {
		// A child may already be observable via rootTurnId before spawn.
		r.spawned[sid] = true
	} else {
		for _, turns := range []map[TurnKey]bool{r.active, r.completed} {
			for key := range turns {
				if key.ThreadID == sid {
					excluded[key.TurnID] = true
				}
			}
		}
	}
	r.exclusions[sid] = append(r.exclusions[sid], excluded)
	r.pending[sid] = true
	r.rematch(sid)
	r.revision++
	r.signal()
}
