package daemon

import (
	"context"
	"io"
	"net"
	"sync"

	"bbx-go/boxes/codex_runner/protocol"
	"bbx-go/boxes/codex_runner/transport"
	"bbx-go/contracts/ports/runner"
)

type message = protocol.Message

type reply struct {
	result   message
	accepted bool
	rule     string
}

type callback struct {
	frame  any
	answer chan reply
}

// One reader owns inbound frames. Callback IDs and writes are serialized
// independently so a slow client never blocks delivery of an earlier answer.
type turnConnection struct {
	reader   *transport.LineReader
	writer   net.Conn
	sending  chan struct{}
	mu       sync.Mutex
	next     int
	waiting  map[int]callback
	done     chan struct{}
	canceled bool // valid after done closes
}

func newConnection(conn net.Conn) *turnConnection {
	return &turnConnection{reader: transport.NewLineReader(conn), writer: conn, sending: make(chan struct{}, 1), waiting: make(map[int]callback), done: make(chan struct{})}
}

func (c *turnConnection) send(ctx context.Context, msg message) error {
	data, err := protocol.Encode(msg)
	if err != nil {
		return err
	}
	select {
	case <-ctx.Done():
		return ctx.Err()
	case c.sending <- struct{}{}:
	}
	defer func() { <-c.sending }()
	return c.writeFrame(ctx, data)
}

func (c *turnConnection) writeFrame(ctx context.Context, data []byte) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	// A canceled partial frame invalidates the stream. Do not append a later frame.
	aborted := make(chan struct{})
	stop := context.AfterFunc(ctx, func() { c.writer.Close(); close(aborted) })
	_, err := c.writer.Write(data)
	if !stop() {
		<-aborted
		return ctx.Err()
	}
	if err != nil {
		c.writer.Close()
	}
	return err
}

func (c *turnConnection) receive() {
	defer close(c.done)
	for {
		msg, err := c.reader.Read(nil, nil)
		if err != nil {
			return
		}
		if len(msg) == 1 && msg["action"] == "cancel" {
			c.canceled = true
			return
		}
		if !c.deliver(msg) {
			return
		}
	}
}

func (c *turnConnection) deliver(msg message) bool {
	c.mu.Lock()
	defer c.mu.Unlock()
	id, _ := msg["approval_id"].(int)
	result, ok := msg["result"].(message)
	pending, found := c.waiting[id]
	if !found || pending.frame != msg["frame_type"] || !ok {
		return false
	}
	rule, _ := msg["rule"].(string)
	select {
	case pending.answer <- reply{result, msg["accepted"] == true, rule}:
	default:
	}
	return true
}

func (c *turnConnection) ask(ctx context.Context, msg message) (reply, error) {
	c.mu.Lock()
	c.next++
	id := c.next
	answer := make(chan reply, 1)
	c.waiting[id] = callback{msg["frame_type"], answer}
	c.mu.Unlock()
	defer func() {
		c.mu.Lock()
		delete(c.waiting, id)
		c.mu.Unlock()
	}()
	msg["approval_id"] = id
	if err := c.send(ctx, msg); err != nil {
		return reply{}, err
	}
	select {
	case r := <-answer:
		return r, nil
	case <-ctx.Done():
		return reply{}, ctx.Err()
	case <-c.done:
		return reply{}, io.EOF
	}
}

func (c *turnConnection) approve(ctx context.Context, method string, params message) (message, bool, string, error) {
	r, err := c.ask(ctx, message{"frame_type": "approval", "method": method, "params": params})
	if err != nil {
		if ctx.Err() != nil {
			return nil, false, "", ctx.Err()
		}
		return protocol.ApprovalPayload(method, params, nil), false, "guard:rpc.callback_error", nil
	}
	return r.result, r.accepted, r.rule, nil
}

func (c *turnConnection) reserveAttempt(ctx context.Context, previous string) (*string, error) {
	r, err := c.ask(ctx, message{"frame_type": "reserve_attempt", "reserve_attempt": previous})
	id, ok := r.result["attempt_id"].(string)
	if !ok {
		return nil, err
	}
	return &id, nil
}

func nullable(v *string) any {
	if v == nil {
		return nil
	}
	return *v
}

func (c *turnConnection) confirmStart(ctx context.Context, attempt string, binding *runner.PoolBinding) error {
	var value any
	if binding != nil {
		value = message{"pool_instance_id": binding.PoolInstanceID, "thread_id": nullable(binding.ThreadID),
			"turn_id": nullable(binding.TurnID), "lease_id": binding.LeaseID, "generation": binding.Generation}
	}
	return c.send(ctx, message{"frame_type": "started_attempt", "started_attempt_id": attempt, "pool_binding": value})
}
