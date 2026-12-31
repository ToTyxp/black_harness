package appserver

import (
	"maps"

	"bbx-go/boxes/codex_runner/protocol"
	"bbx-go/contracts/ports/guard"
)

func (a *AppServer) Dispatch(message Message) error {
	if message["method"] == nil {
		a.receive(message)
		return nil
	}
	method, ok := message["method"].(string)
	if !ok {
		return nil
	}
	params, _ := message["params"].(Message)
	sid := ThreadID(params)
	_, request := message["id"]
	if request && (sid == "" || !guard.IsRPCApprovalMethod(method)) {
		return a.Respond(message, nil)
	}
	if sid == "" {
		return nil
	}
	if request && present(message["_oversized"]) {
		if err := a.Respond(message, nil); err != nil {
			return err
		}
		// Keep ordered denial accounting without sending a second reply.
		message = maps.Clone(message)
		delete(message, "id")
		request = false
	}
	if !a.notify(sid, method, params, message) && request {
		return a.Respond(message, nil)
	}
	return nil
}

func (a *AppServer) started(route *TurnRoute, sid string, tid *string) {
	if tid == nil {
		return
	}
	if !route.Snapshot().Children[sid] {
		a.roots[*tid] = route
	}
	route.Started(sid, *tid)
}

func (a *AppServer) child(sid string, r *TurnRoute) {
	if r != nil && a.routes[sid] == nil {
		a.routes[sid] = r
		r.mu.Lock()
		r.children[sid] = true
		r.signal()
		r.mu.Unlock()
	}
}

func (a *AppServer) item(r *TurnRoute, sid string, item Message) {
	var receivers []any
	switch item["type"] {
	case "subAgentActivity":
		receivers = []any{item["agentThreadId"]}
	case "collabAgentToolCall":
		receivers, _ = item["receiverThreadIds"].([]any)
	default:
		return
	}
	for _, receiver := range receivers {
		child, _ := receiver.(string)
		if child == "" || child == sid {
			continue
		}
		a.child(child, r)
		if (item["tool"] == "spawnAgent" || item["tool"] == "sendInput") && r.Snapshot().Children[child] {
			r.Dispatched(child, sid, item)
		}
	}
}

func (a *AppServer) notify(sid, method string, params, message Message) bool {
	a.mu.Lock()
	defer a.mu.Unlock()
	turn, _ := params["turn"].(Message)
	if root, ok := turn["rootTurnId"].(string); ok {
		a.child(sid, a.roots[root])
	}
	if method == "thread/started" {
		if parent := ParentID(params); parent != sid {
			a.child(sid, a.routes[parent])
		}
	}
	r := a.routes[sid]
	if r == nil {
		return false
	}
	switch method {
	case "item/started", "item/completed":
		item, _ := params["item"].(Message)
		a.item(r, sid, item)
	case "turn/started":
		a.started(r, sid, protocol.TurnID(params))
	case "turn/completed":
		if tid := protocol.TurnID(params); IsTerminal(turn["status"]) && tid != nil {
			r.Finished(sid, *tid)
		}
	}
	return r.enqueue(message)
}
