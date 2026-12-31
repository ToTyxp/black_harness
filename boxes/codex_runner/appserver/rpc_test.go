package appserver

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"io"
	"math"
	"net"
	"os"
	"reflect"
	"slices"
	"strings"
	"testing"
	"testing/synctest"
	"time"

	"bbx-go/boxes/codex_runner/protocol"
	"bbx-go/contracts/primitives/jsonstrict"
)

func check(t *testing.T, err error) {
	t.Helper()
	if err != nil {
		t.Fatal(err)
	}
}
func pair(t *testing.T) (*AppServer, net.Conn, *bufio.Reader) {
	t.Helper()
	local, peer := net.Pipe()
	check(t, peer.SetDeadline(time.Now().Add(5*time.Second)))
	app := NewAppServer("cfg", "pool")
	app.attach(local, local)
	t.Cleanup(func() { peer.Close(); local.Close(); <-app.Done() })
	return app, peer, bufio.NewReader(peer)
}

func sendFrame(t *testing.T, dst io.Writer, msg Message) {
	t.Helper()
	data, err := protocol.Encode(msg)
	check(t, err)
	_, err = dst.Write(data)
	check(t, err)
}

func TestAppServerContract(t *testing.T) {
	data, err := os.ReadFile("../../../tests/fixtures/runnerrpc.json")
	check(t, err)
	doc, err := jsonstrict.Decode(data)
	check(t, err)
	cases := doc.(Message)["cases"].([]any)
	app, peer, in := pair(t)
	r := NewTurnRoute()
	if !app.Route("p", r) || !app.Route("p", r) || app.Route("p", NewTurnRoute()) {
		t.Fatal("root ownership lost")
	}
	sendFrame(t, peer, Message{"method": "turn/started", "params": Message{"threadId": "p", "turn": Message{"id": "root"}}})
	sendFrame(t, peer, Message{"method": "turn/started", "params": Message{"threadId": "c", "turn": Message{"id": "t", "rootTurnId": "root"}}})
	sendFrame(t, peer, Message{"method": "turn/completed", "params": Message{"threadId": "c", "turn": Message{"id": "t", "status": "inProgress"}}})
	sendFrame(t, peer, Message{"method": "item/fileChange/requestApproval", "id": 1, "params": Message{"threadId": "missing"}})
	reply, err := protocol.ReadFrame(in)
	check(t, err)
	if !reflect.DeepEqual(reply, cases[1]) {
		t.Fatalf("approval result %+v", reply)
	}
	s := r.Snapshot()
	for _, key := range cases[0].(Message)["active"].([]any) {
		pair := key.([]any)
		if !s.Active[TurnKey{pair[0].(string), pair[1].(string)}] {
			t.Errorf("missing turn %v", pair)
		}
	}
	if !slices.Equal(app.ThreadIDs(r), []string{"c", "p"}) || !s.Children["c"] || len(s.Completed) != 0 || len(r.StartDetaching()) != cases[0].(Message)["queued"] {
		t.Fatalf("unexpected route %+v", s)
	}
	if app.ForgetIfIdle(r, s) {
		t.Fatal("forgot active route")
	}
	r.Finished("p", "root")
	r.Finished("c", "t")
	stale := r.Snapshot()
	check(t, app.Dispatch(Message{"method": "thread/started", "params": Message{"thread": Message{"id": "late", "parentThreadId": "p"}}}))
	if app.ForgetIfIdle(r, stale) || !slices.Contains(app.ThreadIDs(r), "late") {
		t.Fatal("child lost between final observation and removal")
	}
	if !app.ForgetIfIdle(r, r.Snapshot()) {
		t.Fatal("idle route not removed")
	}
	if len(app.ThreadIDs(r)) != 0 || app.Replacement() == app {
		t.Fatal("old routes retained")
	}
}

func TestCallsAndShutdown(t *testing.T) {
	app, peer, in := pair(t)
	r := NewTurnRoute()
	app.Route("p", r)
	ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
	defer cancel()
	send := func(method string) (int, <-chan response) {
		result := make(chan response, 1)
		go func() {
			msg, err := app.Call(ctx, method, Message{"threadId": "p"})
			result <- response{msg, err}
		}()
		req, err := protocol.ReadFrame(in)
		check(t, err)
		if req["method"] != method {
			t.Fatalf("rpc order %+v", req)
		}
		return req["id"].(int), result
	}
	first, a := send("turn/start")
	second, b := send("probe")
	sendFrame(t, peer, Message{"id": second, "result": Message{"sibling": true}})
	if result := <-b; result.err != nil || result.result["sibling"] != true {
		t.Fatal(result)
	}
	check(t, app.Dispatch(Message{"id": "1", "result": Message{}}))
	check(t, app.Dispatch(Message{"id": first, "result": Message{"turnId": "t"}, "_oversized": true}))
	var oversized *RPCOversized
	if result := <-a; !errors.As(result.err, &oversized) || oversized.Error() == "" || !r.Snapshot().Active[TurnKey{"p", "t"}] {
		t.Fatal(result)
	}
	for _, tc := range []struct {
		msg  Message
		want string
	}{
		{Message{"error": nil}, "Ambiguous RPC response"},
		{Message{"result": Message{}, "error": 1}, "Ambiguous RPC response"},
		{Message{"error": "rejected"}, "rejected"},
		{Message{"result": "invalid"}, "Invalid RPC result"},
	} {
		id, reply := send("probe")
		tc.msg["id"] = id
		sendFrame(t, peer, tc.msg)
		if got := <-reply; got.err == nil || got.err.Error() != tc.want {
			t.Fatalf("reply %+v", got)
		}
	}
	_, pending := send("probe")
	check(t, peer.Close())
	<-app.Done()
	if got := <-pending; got.err == nil || got.err.Error() != "Codex app-server closed its stream" {
		t.Fatal(got)
	}
	if _, err := app.Call(ctx, "late", nil); err == nil {
		t.Fatal("late request")
	}
	if sentinel, err := r.Next(ctx); err != nil || sentinel != nil {
		t.Fatal(sentinel, err)
	}
}

func TestRoutingAndDetach(t *testing.T) {
	app, peer, in := pair(t)
	r := NewTurnRoute()
	app.Route("p", r)
	app.Route("taken", NewTurnRoute())
	check(t, app.Dispatch(Message{"method": 42}))
	check(t, app.Dispatch(Message{"method": "other"}))
	check(t, app.Dispatch(Message{"method": "thread/started", "params": Message{"thread": Message{"id": "c", "parentThreadId": "p"}}}))
	for _, item := range []Message{
		{"type": "subAgentActivity", "agentThreadId": "s"},
		{"type": "collabAgentToolCall", "tool": "spawnAgent", "receiverThreadIds": []any{"", "p", "taken", "c"}},
		{"type": "commandExecution"},
	} {
		check(t, app.Dispatch(Message{"method": "item/completed", "params": Message{"threadId": "p", "item": item}}))
	}
	check(t, app.Dispatch(Message{"method": "turn/started", "params": Message{"threadId": "c"}}))
	check(t, app.Dispatch(Message{"method": "turn/completed", "params": Message{"threadId": "c", "turn": Message{"status": "completed", "id": "x"}}}))
	if !slices.Equal(app.ThreadIDs(r), []string{"c", "p", "s"}) || !r.Snapshot().Completed[TurnKey{"c", "x"}] || len(r.Snapshot().Pending) != 0 {
		t.Fatal(r.Snapshot())
	}
	approval := Message{"method": "item/fileChange/requestApproval", "params": Message{"threadId": "c"}, "id": 4, "_oversized": true}
	sendFrame(t, peer, approval)
	denied, err := protocol.ReadFrame(in)
	check(t, err)
	if denied["result"].(Message)["decision"] != "decline" {
		t.Fatal(denied)
	}
	sendFrame(t, peer, Message{"id": 5, "method": "unsupported"})
	unknown, err := protocol.ReadFrame(in)
	check(t, err)
	if protocol.ErrorPayload(unknown["error"]).(Message)["code"] != -32601 {
		t.Fatal(unknown)
	}
	events := r.StartDetaching()
	if len(events) != 7 || events[6]["id"] != nil {
		t.Fatalf("double reply risk %+v", events)
	}
	delete(approval, "_oversized")
	sendFrame(t, peer, approval)
	reply, err := protocol.ReadFrame(in)
	check(t, err)
	if !reflect.DeepEqual(denied, reply) {
		t.Fatal(reply)
	}
}

func TestStreamFailures(t *testing.T) {
	empty := NewAppServer("", "")
	if _, err := empty.Call(t.Context(), "one", nil); err == nil {
		t.Fatal("missing server")
	}
	if err := empty.Dispatch(Message{"method": "item/fileChange/requestApproval", "id": 1, "params": Message{"threadId": "s"}, "_oversized": true}); err == nil {
		t.Fatal("lost denial failure")
	}
	app, peer, _ := pair(t)
	if err := app.Send(Message{"bad": make(chan int)}); err == nil {
		t.Fatal("invalid envelope")
	}
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	if _, err := app.Call(ctx, "cancel", nil); !errors.Is(err, context.Canceled) {
		t.Fatal(err)
	}
	if _, err := NewTurnRoute().Next(ctx); !errors.Is(err, context.Canceled) {
		t.Fatal(err)
	}
	check(t, peer.Close())
	if err := app.Send(Message{}); err == nil {
		t.Fatal("closed stream")
	}
}

func TestCancelRPC(t *testing.T) {
	// Reading the last frame does not imply the writer has returned. Let
	// runnable senders finish before the reply deadline can advance.
	synctest.Test(t, checkCancelRPC)
}

func checkCancelRPC(t *testing.T) {
	app, peer, in := pair(t)
	cancelled, cancel := context.WithCancel(t.Context())
	cancel()
	if _, err := app.Call(cancelled, "turn/start", Message{"threadId": "s"}); !errors.Is(err, context.Canceled) {
		t.Fatalf("prior cancellation: %v", err)
	}
	pending, stop := context.WithCancel(t.Context())
	defer stop()
	result := make(chan error, 1)
	go func() { _, err := app.Call(pending, "first", Message{}); result <- err }()
	// Read one byte to leave the first frame in flight.
	var byteOne [1]byte
	_, err := io.ReadFull(peer, byteOne[:])
	check(t, err)
	stop()
	if err := <-result; !errors.Is(err, context.Canceled) {
		t.Fatal(err)
	}
	wait, expire := context.WithTimeout(t.Context(), 100*time.Millisecond)
	defer expire()
	if _, err := app.Call(wait, "blocked", Message{}); !errors.Is(err, context.DeadlineExceeded) {
		t.Fatal(err)
	}
	tail, err := in.ReadBytes('\n')
	check(t, err)
	frame, err := protocol.DecodeFrame(append(byteOne[:], tail...))
	check(t, err)
	if frame["method"] != "first" || frame["id"] != 1 {
		t.Fatalf("cancelled request leaked: %v", frame)
	}
	replyCtx, stopReply := context.WithTimeout(t.Context(), 200*time.Millisecond)
	defer stopReply()
	go func() { _, err := app.Call(replyCtx, "last", Message{}); result <- err }()
	frame, err = protocol.ReadFrame(in)
	check(t, err)
	if frame["method"] != "last" {
		t.Fatal("cancelled waiter wrote a frame")
	}
	if err := <-result; !errors.Is(err, context.DeadlineExceeded) {
		t.Fatal(err)
	}
}

func TestQueueWake(t *testing.T) {
	r := NewTurnRoute()
	ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
	defer cancel()
	go r.enqueue(Message{"method": "queued"})
	msg, err := r.Next(ctx)
	check(t, err)
	got, _ := json.Marshal(msg)
	if string(got) != `{"method":"queued"}` {
		t.Fatal(msg)
	}
}

func TestStructuredRejection(t *testing.T) {
	err := RPCRejected{Payload: Message{"code": 404, "context": []any{nil, true, false, Message{"note": "missing"}}, "message": "bad request"}}
	if err.Error() != `{'code': 404, 'context': [None, True, False, {'note': 'missing'}], 'message': 'bad request'}` {
		t.Fatal(err.Error())
	}
}

func TestRPCWireRejection(t *testing.T) {
	app, peer, r := pair(t)
	tests := []struct{ raw, want string }{
		{`{"message":"reason","code":12,"rate":1.0}`, `{'message': 'reason', 'code': 12, 'rate': 1.0}`},
		{`{"rate":1.0,"code":12,"message":"reason"}`, `{'rate': 1.0, 'code': 12, 'message': 'reason'}`},
		{`false`, "False"}, {`{}`, "{}"}, {`0`, "0"}, {`[]`, "[]"},
	}
	for i, tc := range tests {
		result := make(chan error, 1)
		go func() { _, err := app.Call(t.Context(), "test", Message{}); result <- err }()
		req, err := protocol.ReadFrame(r)
		check(t, err)
		id, err := json.Marshal(req["id"])
		check(t, err)
		_, err = io.WriteString(peer, `{"id":`+string(id)+`,"error":`+tc.raw+"}\n")
		check(t, err)
		var rej *RPCRejected
		if got := <-result; !errors.As(got, &rej) || got.Error() != tc.want {
			t.Fatalf("%s: %v", tc.raw, got)
		}
		if i < 2 && rej.Payload.(Message)["code"] != 12 {
			t.Fatal("lost catalog metadata")
		}
	}
	if ErrorDetail(math.Inf(1)) != "inf" {
		t.Fatal("nonfinite rendering")
	}
}

func TestEmptyFailureAndExplicitRejection(t *testing.T) {
	for _, raw := range []string{"false", "0", "[]", "{}", "null"} {
		msg, err := protocol.ReadFrame(bufio.NewReader(strings.NewReader(`{"error":` + raw + "}\n")))
		check(t, err)
		if got := FailureDetail(msg["error"], "failed"); got != "failed" {
			t.Fatalf("empty %s yielded %s", raw, got)
		}
	}
	if got := FailureDetail("  x ", "failed"); got != "  x " {
		t.Fatalf("changed failure text %q", got)
	}
	if got := (&RPCRejected{Payload: false}).Error(); got != "False" {
		t.Fatal(got)
	}
	if got := ErrorDetail(strings.Repeat("测", 400)); len(got) != 497 || !strings.Contains(got, "elided 741 bytes") {
		t.Errorf("changed UTF-8 budget: %d", len(got))
	}
}
