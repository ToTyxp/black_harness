package daemon

import (
	"context"
	"encoding/json"
	"errors"
	"net"
	"os"
	"reflect"
	"testing"
	"time"

	"bbx-go/boxes/codex_runner/defaults"
	"bbx-go/boxes/codex_runner/protocol"
	"bbx-go/boxes/codex_runner/transport"
	"bbx-go/contracts/ports/runner"
)

func pipe(t *testing.T) (*turnConnection, net.Conn) {
	local, peer := net.Pipe()
	t.Cleanup(func() { peer.Close(); local.Close() })
	return newConnection(local), peer
}

func receiveFrame(t *testing.T, reader *transport.LineReader) message {
	t.Helper()
	timeout := defaults.PoolRequestTimeout
	frame, err := reader.Read(&timeout, nil)
	if err != nil {
		t.Fatal(err)
	}
	return frame
}
func sendFrame(t *testing.T, conn net.Conn, frame message) {
	t.Helper()
	data, err := protocol.Encode(frame)
	if err != nil {
		t.Fatal(err)
	}
	if _, err = conn.Write(data); err != nil {
		t.Fatal(err)
	}
}

func TestTurnConnection(t *testing.T) {
	var f struct {
		Cases   []message
		Replies []struct {
			Frame    message
			Canceled bool
		}
	}
	data, err := os.ReadFile("../../../tests/fixtures/poolconnection.json")
	if err != nil {
		t.Fatal(err)
	}
	if err = json.Unmarshal(data, &f); err != nil || len(f.Cases) == 0 {
		t.Fatal(err)
	}
	conn, peer := pipe(t)
	sid, tid := "r", "t"
	b := runner.PoolBinding{PoolInstanceID: "p", ThreadID: &sid, TurnID: &tid, LeaseID: "l", Generation: 1}
	done := make(chan error, 1)
	go func() { done <- conn.confirmStart(t.Context(), "a", &b) }()
	reader := transport.NewLineReader(peer)
	got := receiveFrame(t, reader)
	raw, err := json.Marshal(got)
	if err != nil {
		t.Fatal(err)
	}
	var normalized message
	if err := json.Unmarshal(raw, &normalized); err != nil || !reflect.DeepEqual(normalized, f.Cases[0]) {
		t.Fatal(got, err)
	}
	if err := <-done; err != nil {
		t.Fatal(err)
	}
	go func() { done <- conn.confirmStart(t.Context(), "a", nil) }()
	if frame := receiveFrame(t, reader); frame["pool_binding"] != nil {
		t.Fatal(frame)
	}
	if err := <-done; err != nil {
		t.Fatal(err)
	}
	for _, tc := range f.Replies {
		c, p := pipe(t)
		go c.receive()
		sendFrame(t, p, tc.Frame)
		<-c.done
		if c.canceled != tc.Canceled {
			t.Fatal(tc)
		}
	}
	if nullable(nil) != nil {
		t.Fatal("unexpected value")
	}
}

func TestTurnCallbacks(t *testing.T) {
	c, p := pipe(t)
	reader := transport.NewLineReader(p)
	go c.receive()
	done := make(chan error, 1)
	go func() {
		_, accepted, rule, err := c.approve(t.Context(), "verify", message{})
		if !accepted || rule != "allowed" || err != nil {
			done <- errors.New("approval not delivered")
			return
		}
		id, err := c.reserveAttempt(t.Context(), "x")
		if id == nil || *id != "x:2" || err != nil {
			done <- errors.New("reservation not delivered")
			return
		}
		done <- nil
	}()
	for i, kind := range []string{"approval", "reserve_attempt"} {
		request := receiveFrame(t, reader)
		if request["frame_type"] != kind || request["approval_id"] != i+1 {
			t.Fatal(request)
		}
		sendFrame(t, p, message{"approval_id": i + 1, "frame_type": kind, "result": message{"attempt_id": "x:2"}, "rule": "allowed", "accepted": true})
	}
	if err := <-done; err != nil {
		t.Fatal(err)
	}
	p.Close()
	<-c.done
	if c.canceled {
		t.Fatal("EOF became cancellation")
	}
}

func TestWrongCallbackAndCanceledWait(t *testing.T) {
	c, p := pipe(t)
	go c.receive()
	go func() {
		_, _ = transport.NewLineReader(p).Read(nil, nil)
		_, _ = p.Write([]byte("{\"approval_id\":1,\"frame_type\":\"approval\",\"result\":{}}\n"))
	}()
	if id, err := c.reserveAttempt(t.Context(), "x"); err == nil || id != nil {
		t.Fatal("wrong callback accepted")
	}
	if err := c.send(t.Context(), message{"invalid": make(chan int)}); err == nil {
		t.Fatal("invalid JSON sent")
	}
	p.Close()
	if _, accepted, rule, err := c.approve(t.Context(), "method", message{}); err != nil || accepted || rule != "guard:rpc.callback_error" {
		t.Fatal(accepted, rule, err)
	}
	checkCanceledApprovalWait(t)
}

func checkCanceledApprovalWait(t *testing.T) {
	t.Helper()
	c, p := pipe(t)
	ctx, cancel := context.WithCancel(t.Context())
	defer cancel()
	result := make(chan error, 1)
	go func() {
		_, _, _, err := c.approve(ctx, "method", message{})
		result <- err
	}()
	reader := transport.NewLineReader(p)
	if frame := receiveFrame(t, reader); frame["frame_type"] != "approval" || frame["approval_id"] != 1 {
		t.Fatal("expected approval request", frame)
	}

	// Reading the approval does not guarantee Write has returned. A second
	// serialized frame can pass only after its cancellation hook is disarmed.
	sendStart := func(attempt string) {
		t.Helper()
		done := make(chan error, 1)
		go func() { done <- c.confirmStart(t.Context(), attempt, nil) }()
		frame := receiveFrame(t, reader)
		if frame["frame_type"] != "started_attempt" || frame["started_attempt_id"] != attempt {
			t.Fatal("unexpected start frame", frame)
		}
		if err := <-done; err != nil {
			t.Fatal(err)
		}
	}
	sendStart("before-cancel")
	cancel()
	select {
	case err := <-result:
		if !errors.Is(err, context.Canceled) {
			t.Fatal(err)
		}
	case <-time.After(defaults.PoolRequestTimeout):
		t.Fatal("approval wait did not cancel")
	}
	if len(c.waiting) != 0 {
		t.Fatal("callback leaked")
	}
	// Canceling a wait must leave the stream usable, unlike a partial write.
	sendStart("after-cancel")
}

type blockedWrite struct {
	net.Conn
	entered chan struct{}
}

func (b *blockedWrite) Write(data []byte) (int, error) {
	close(b.entered)
	return b.Conn.Write(data)
}

func TestCancelBeforeAndDuringSend(t *testing.T) {
	c, peer := pipe(t)
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	c.sending <- struct{}{}
	if _, err := c.reserveAttempt(ctx, "reserved"); !errors.Is(err, context.Canceled) {
		t.Fatal(err)
	}
	<-c.sending
	// A canceled callback must not own any bytes in the pipe.
	if err := c.writeFrame(ctx, []byte("never")); !errors.Is(err, context.Canceled) {
		t.Fatal(err)
	}
	if err := c.confirmStart(ctx, "never", nil); !errors.Is(err, context.Canceled) {
		t.Fatal(err)
	}
	blocked := &blockedWrite{c.writer, make(chan struct{})}
	c.writer = blocked
	ctx, cancel = context.WithCancel(t.Context())
	defer cancel()
	result := make(chan error, 1)
	go func() { result <- c.confirmStart(ctx, "in-flight", nil) }()
	<-blocked.entered
	cancel()
	select {
	case err := <-result:
		if !errors.Is(err, context.Canceled) {
			t.Fatal(err)
		}
	case <-time.After(defaults.PoolRequestTimeout):
		t.Fatal("stuck callback")
	}
	if _, err := peer.Read(make([]byte, 1)); err == nil {
		t.Fatal("bytes accepted after abort")
	}
}
