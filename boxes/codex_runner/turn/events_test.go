package turn

import (
	"context"
	"errors"
	"testing"
	"time"

	"bbx-go/boxes/codex_runner/appserver"
	"bbx-go/boxes/codex_runner/protocol"
	"bbx-go/contracts/ports/guard"
	"bbx-go/contracts/ports/runner"
)

type approvalRPC struct {
	*fixedRPC
	last   Message
	err    error
	closed chan struct{}
}

func (a *approvalRPC) Respond(msg, result Message) error { a.last = result; return a.err }
func (a *approvalRPC) Done() <-chan struct{}             { return a.closed }

func TestTurnEvents(t *testing.T) {
	tc := frozen(t, "runnerevents")
	a := app()
	tr, err := New(a, request(t), TurnOptions{})
	must(t, err)
	tr.tid = "t"
	a.Route("s", tr.route)
	for _, msg := range tc["events"].([]any) {
		body, err := protocol.Encode(msg.(Message))
		must(t, err)
		event, err := protocol.DecodeFrame(body)
		must(t, err)
		must(t, a.Dispatch(event))
	}
	result, err := tr.Events(t.Context())
	must(t, err)
	if result["status"] != tc["status"] || result["final"] != tc["final"] || result["metrics"].(Message)["partial_output_bytes"] != tc["bytes"] {
		t.Fatal(result)
	}
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	if _, err := tr.Events(ctx); !errors.Is(err, context.Canceled) {
		t.Fatal(err)
	}
}

func event(method string, params Message) Message {
	if params == nil {
		params = Message{}
	}
	if _, ok := params["threadId"]; !ok {
		params["threadId"] = "s"
	}
	return Message{"method": method, "params": params}
}

func TestEventFailures(t *testing.T) {
	tr := trial(t)
	tr.tid = "t"
	for _, msg := range []Message{
		event("thread/settings/updated", Message{"threadSettings": 42}),
		event("thread/settings/updated", Message{"approvalPolicy": "never"}),
		event("thread/settings/updated", Message{"threadId": "c", "approvalPolicy": "never"}),
		event("turn/started", Message{"turn": Message{"approvalPolicy": "never"}}),
		event("turn/completed", Message{"turn": Message{"id": "t", "status": "bad"}}),
		event("turn/completed", Message{"turn": Message{"id": "t", "status": "completed", "approvalPolicy": "never"}}),
	} {
		if _, err := tr.event(t.Context(), msg); err == nil {
			t.Errorf("expected rejection: %v", msg)
		}
	}
	for _, msg := range []Message{
		event("thread/tokenUsage/updated", Message{"tokenUsage": Message{}}),
		event("turn/completed", Message{"turn": Message{"id": "t", "status": "inProgress"}}),
		event("item/completed", Message{"turnId": "other"}),
		event("item/started", Message{"delivery": "async"}),
		event("item/agentMessage/delta", Message{}),
		event("item/started", Message{"item": Message{"type": "agentMessage", "phase": "commentary", "id": "a"}}),
		event("item/completed", Message{"item": Message{"type": "agentMessage", "id": "a", "text": "hidden"}}),
	} {
		if out, err := tr.event(t.Context(), msg); err != nil || out != nil {
			t.Errorf("unexpected terminal %v %v", out, err)
		}
	}
	msg := event("item/agentMessage/delta", Message{"itemId": "a"})
	msg["_oversized"] = true
	_, err := tr.event(t.Context(), msg)
	must(t, err)
	if !tr.output.meta["a"].gap || tr.output.final != "" {
		t.Fatal("lost gap")
	}
	cmd := Message{"type": "commandExecution", "id": "same", "command": "pwd", "exitCode": 1}
	for i := range 2 {
		tr.itemEvent("s", "item/completed", Message{"item": cmd, "turnId": "t"}, true, i == 0)
	}
	if tr.output.repeats != 1 {
		t.Fatal("duplicate completion counted")
	}
	for i := 0; i < runner.MaxConsecutiveCmdFailures; i++ {
		cmd["id"] = string(rune('a' + i))
		out, err := tr.event(t.Context(), event("item/completed", Message{"turnId": "t", "item": cmd}))
		must(t, err)
		if i == runner.MaxConsecutiveCmdFailures-1 && out["reason"] != "turn_loop_breaker" {
			t.Fatal("repeats not stopped")
		}
	}
}

func TestFileApproval(t *testing.T) {
	a := &approvalRPC{fixedRPC: app(), closed: make(chan struct{})}
	tr := trial(t)
	tr.app = a
	tr.tid = "t"
	change := Message{"path": "a", "kind": Message{"type": "update", "move_path": "b"}, "diff": "private"}
	req := event(guard.RPCFileChangeApproval, Message{"turnId": "t", "itemId": "x"})
	req["id"] = 1
	tr.itemEvent("s", "item/fileChange/patchUpdated", Message{"turnId": "t", "itemId": "x", "changes": []any{change}}, true, false)
	tr.options.Approve = func(ctx context.Context, method string, p Message) (Message, bool, string, error) {
		entry := p["changes"].([]any)[0].(Message)
		if entry["path"] != "a" || entry["diff"] != nil {
			t.Error("private diff or missing path")
		}
		return Message{"decision": "accept"}, true, "allowed", nil
	}
	_, err := tr.event(t.Context(), req)
	must(t, err)
	if a.last["decision"] != "accept" || req["params"].(Message)["changes"] != nil || tr.usage.ApprovalGreen != 1 {
		t.Fatal("approval binding")
	}
	tr.options.Approve = func(context.Context, string, Message) (Message, bool, string, error) {
		return Message{}, false, "blocked", nil
	}
	_, err = tr.event(t.Context(), req)
	must(t, err)
	req["_oversized"] = true
	var out Message
	for i := 1; i < runner.MaxConsecutiveApprovalDenials; i++ {
		out, err = tr.event(t.Context(), req)
		must(t, err)
	}
	if out["reason"] != "turn_loop_breaker" {
		t.Fatal(out)
	}
	delete(req, "_oversized")
	req["params"].(Message)["turnId"] = "stale"
	_, err = tr.event(t.Context(), req)
	must(t, err)
	if a.last != nil {
		t.Fatal("stale approval")
	}
	_, err = tr.event(t.Context(), event("turn/completed", Message{"turnId": "t", "turn": Message{"id": "t", "status": "completed"}}))
	must(t, err)
	if len(tr.fileChanges) != 0 {
		t.Fatal("stale paths")
	}
}

func TestApprovalAbort(t *testing.T) {
	a := &approvalRPC{fixedRPC: app(), closed: make(chan struct{})}
	tr := trial(t)
	tr.app = a
	req := event(guard.RPCCommandApproval, nil)
	req["id"] = 1
	for _, err := range []error{nil, context.Canceled} {
		tr.options.Approve = func(context.Context, string, Message) (Message, bool, string, error) { return nil, false, "", err }
		a.err = context.Canceled
		if _, err := tr.event(t.Context(), req); err == nil {
			t.Fatal("approval error lost")
		}
	}
	// Both the caller and the callback can return context.Canceled. Hold
	// the callback until the caller has sent the denial and returned.
	release := make(chan struct{})
	tr.options.Approve = func(ctx context.Context, _ string, _ Message) (Message, bool, string, error) {
		<-ctx.Done()
		<-release
		return nil, false, "", ctx.Err()
	}
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	a.last = Message{}
	_, err := tr.event(ctx, req)
	close(release)
	if !errors.Is(err, context.Canceled) || a.last != nil {
		t.Fatalf("canceled approval: err=%v, last response=%v", err, a.last)
	}
	close(a.closed)
	if _, err := tr.event(t.Context(), req); err == nil {
		t.Fatal("closed peer")
	}
}

func TestRejectChangeSnapshots(t *testing.T) {
	tr := trial(t)
	for _, change := range []any{
		nil, Message{"path": "x"}, Message{"path": "x", "kind": Message{}, "diff": "d"},
		Message{"path": "x", "kind": Message{"type": "add", "wrong": true}, "diff": "d"},
		Message{"path": "x", "kind": Message{"type": "delete", "move_path": "y"}, "diff": "d"},
	} {
		tr.snapshotChanges("s", "item/started", Message{"turnId": "t", "item": Message{"id": "i", "type": "fileChange", "changes": []any{change}}}, false)
		if len(tr.fileChanges) != 0 {
			t.Errorf("accepted %+v", change)
		}
	}
	tr.snapshotChanges("s", "item/fileChange/patchUpdated", Message{"turnId": "t", "itemId": "i"}, false)
	if len(tr.fileChanges) != 0 {
		t.Error("empty patch reused")
	}
}

func TestClosedQueue(t *testing.T) {
	tr := trial(t)
	ctx, cancel := context.WithTimeout(t.Context(), 50*time.Millisecond)
	defer cancel()
	_, err := tr.Events(ctx)
	if !errors.Is(err, context.DeadlineExceeded) {
		t.Fatal(err)
	}
	if _, err := tr.event(t.Context(), nil); !errors.Is(err, appserver.RPCError("Codex app-server closed its stream")) {
		t.Fatal(err)
	}
}
