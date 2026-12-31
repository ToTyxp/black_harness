package turn

import (
	"context"
	"maps"
	"strings"

	"bbx-go/boxes/codex_runner/appserver"
	"bbx-go/boxes/codex_runner/protocol"
	"bbx-go/boxes/codex_runner/settings"
	"bbx-go/contracts/ports/guard"
	"bbx-go/contracts/ports/runner"
)

func (t *Turn) Events(ctx context.Context) (Message, error) {
	for {
		if err := ctx.Err(); err != nil {
			return nil, err
		}
		msg, err := t.route.Next(ctx)
		if err != nil {
			return nil, err
		}
		if result, err := t.event(ctx, msg); err != nil || result != nil {
			return result, err
		}
	}
}

func (t *Turn) event(ctx context.Context, msg Message) (Message, error) {
	if msg == nil {
		return nil, appserver.RPCError("Codex app-server closed its stream")
	}
	method := text(msg["method"])
	params, _ := msg["params"].(Message)
	sid := appserver.ThreadID(params)
	matches := sid == t.sid && (params["turnId"] == nil || params["turnId"] == t.tid)
	routed := matches || sid != t.sid
	over := msg["_oversized"] == true
	if _, request := msg["id"]; request || over && guard.IsRPCApprovalMethod(method) {
		if over && guard.IsRPCApprovalMethod(method) {
			return t.denied("guard:rpc.oversized_request"), nil
		}
		if !routed || !guard.IsRPCApprovalMethod(method) {
			return nil, t.app.Respond(msg, nil)
		}
		return t.handleApproval(ctx, msg, params)
	}
	if !routed && method != "turn/completed" {
		return nil, nil
	}
	switch {
	case strings.HasPrefix(method, "item/"):
		if t.itemEvent(sid, method, params, matches, over) {
			return t.Result(1, "turn_loop_breaker", ""), nil
		}
	case method == "thread/tokenUsage/updated":
		if usage, ok := params["tokenUsage"].(Message); ok {
			t.mu.Lock()
			t.usage.Update(sid, usage)
			t.mu.Unlock()
		}
	case method == "thread/settings/updated":
		config := params
		if raw, ok := params["threadSettings"]; ok {
			config, _ = raw.(Message)
			if config == nil {
				return nil, settings.SandboxMismatch("Invalid Codex thread settings")
			}
		}
		if matches {
			return nil, t.applySettings(config, false)
		}
		return nil, t.checkSettings(config, false)
	case matches && method == "turn/started":
		if inner, ok := params["turn"].(Message); ok {
			return nil, t.checkSettings(inner, false)
		}
	case method == "turn/completed":
		if id := protocol.TurnID(params); id != nil {
			maps.DeleteFunc(t.fileChanges, func(key [3]string, _ []any) bool { return key[0] == sid && key[1] == *id })
		}
		turn, _ := params["turn"].(Message)
		if matches && turn["id"] == t.tid && turn["status"] != "inProgress" {
			if !appserver.IsTerminal(turn["status"]) {
				return nil, appserver.RPCError("Unknown turn completion status")
			}
			if err := t.checkSettings(turn, false); err != nil {
				return nil, err
			}
			return t.Complete(turn, over), nil
		}
	}
	return nil, nil
}

func (t *Turn) itemEvent(sid, method string, params Message, matches, over bool) bool {
	t.mu.Lock()
	defer t.mu.Unlock()
	startOrEnd := method == "item/started" || method == "item/completed"
	if startOrEnd || method == "item/fileChange/patchUpdated" {
		t.snapshotChanges(sid, method, params, over)
	}
	item, _ := params["item"].(Message)
	if over && startOrEnd && item["type"] == "commandExecution" {
		t.output.lastCommand = signature{}
		t.output.repeats = 0
	}
	if params["delivery"] == "async" {
		return false
	}
	isDelta := matches && method == "item/agentMessage/delta"
	if isDelta {
		id, ok := params["itemId"].(string)
		if !ok || t.output.meta[id].delivery == "async" {
			return false
		}
		if over {
			t.output.remember(Message{"id": id}, true)
			return false
		}
	}
	if matches && !over {
		t.usage.RecordStream(method, params)
	}
	if isDelta {
		return t.recordDelta(params)
	}
	if !startOrEnd || item == nil {
		return false
	}
	complete := method == "item/completed"
	if matches && !complete && item["type"] == "agentMessage" {
		t.output.remember(item, false)
	}
	n := len(t.usage.Steps)
	t.usage.RecordStep(sid, params, item)
	advanced := len(t.usage.Steps) > n
	id, ok := item["id"].(string)
	key := [2]string{sid, id}
	if _, tracked := t.usage.Steps[key]; complete && ok && tracked {
		if t.completedSteps[key] {
			return false
		}
		t.completedSteps[key] = true
		advanced = true
	}
	if advanced && item["status"] != "declined" {
		t.heartbeat(true)
	}
	if !complete {
		return false
	}
	if matches {
		t.output.record(item, over)
	}
	return t.output.repeated(sid, item)
}

func (t *Turn) snapshotChanges(sid, method string, params Message, over bool) {
	patch := method == "item/fileChange/patchUpdated"
	source, _ := params["item"].(Message)
	id := text(source["id"])
	if patch {
		source = params
		id = text(params["itemId"])
	}
	key := [3]string{sid, text(params["turnId"]), id}
	for _, part := range key {
		if strings.TrimSpace(part) == "" {
			clear(t.fileChanges)
			return
		}
	}
	delete(t.fileChanges, key)
	if over || method == "item/completed" || params["delivery"] == "async" || !patch && source["type"] != "fileChange" {
		return
	}
	changes, _ := source["changes"].([]any)
	if len(changes) == 0 {
		return
	}
	paths := make([]any, 0, len(changes))
	for _, entry := range changes {
		change, _ := entry.(Message)
		kind, _ := change["kind"].(Message)
		if !validChange(change, kind) {
			return
		}
		paths = append(paths, Message{"path": change["path"], "kind": kind})
	}
	t.fileChanges[key] = paths
}

func validChange(change, kind Message) bool {
	if strings.TrimSpace(text(change["path"])) == "" {
		return false
	}
	if _, ok := change["diff"].(string); !ok || len(change) != 3 {
		return false
	}
	switch kind["type"] {
	case "add", "delete", "update":
	default:
		return false
	}
	for key := range kind {
		if key != "type" && key != "move_path" {
			return false
		}
	}
	move := kind["move_path"]
	return move == nil || (kind["type"] == "update" && strings.TrimSpace(text(move)) != "")
}

func (t *Turn) denied(rule string) Message {
	t.mu.Lock()
	defer t.mu.Unlock()
	t.usage.RecordDenial(rule)
	t.denials++
	if t.denials >= runner.MaxConsecutiveApprovalDenials {
		return t.result(1, "turn_loop_breaker", "")
	}
	return nil
}

type approval struct {
	payload  Message
	accepted bool
	rule     string
	err      error
}

func (t *Turn) handleApproval(ctx context.Context, message, params Message) (Message, error) {
	method := text(message["method"])
	_, changes := params["changes"]
	_, provided := params["fileChanges"]
	if method == guard.RPCFileChangeApproval && !changes && !provided {
		key := [3]string{appserver.ThreadID(params), text(params["turnId"]), text(params["itemId"])}
		if paths := t.fileChanges[key]; len(paths) > 0 {
			params = maps.Clone(params)
			params["changes"] = paths
		}
	}
	result := make(chan approval, 1)
	work, cancel := context.WithCancel(ctx)
	defer cancel()
	go func() {
		var r approval
		r.payload, r.accepted, r.rule, r.err = t.options.Approve(work, method, params)
		result <- r
	}()
	select {
	case <-t.app.Done():
		return nil, appserver.RPCError("Codex app-server closed its stream")
	case <-ctx.Done():
		t.app.Respond(message, nil)
		return nil, ctx.Err()
	case reply := <-result:
		if reply.err != nil {
			return nil, reply.err
		}
		if err := t.app.Respond(message, reply.payload); err != nil {
			return nil, err
		}
		if !reply.accepted {
			return t.denied(reply.rule), nil
		}
		t.mu.Lock()
		t.heartbeat(false)
		t.usage.ApprovalGreen++
		t.denials = 0
		t.mu.Unlock()
		return nil, nil
	}
}
