// Package transport manages private connections to the local Codex pool.
package transport

import (
	"bytes"
	"errors"
	"io"
	"maps"
	"net"
	"os"
	"time"

	"bbx-go/boxes/codex_runner/defaults"
	"bbx-go/boxes/codex_runner/protocol"
	"bbx-go/contracts/ports/runner"
)

const (
	Lock       = "pool.lock"
	LaunchLock = ".pool-launch.lock"
	readChunk  = 64 * 1024
)

// The ready daemon inherits its own reference to the borrowed lock. The
// caller owns the connection returned by Connect or Exchange.
type PoolTransport interface {
	Launch(config string, lock *os.File, identity protocol.Message, proxy map[string]string, deadline time.Time, deniedPaths []string, check runner.CancelCheck) error
	Connect(config string, state protocol.Message, timeout time.Duration) (net.Conn, error)
}

var ErrTurnCancelled = errors.New("turn cancelled")

// ControlInterval bounds a single control request during pool startup or
// rotation. The caller checks cancellation and retains its overall deadline.
func ControlInterval(check runner.CancelCheck) time.Duration {
	if check != nil {
		return defaults.CancelPoll
	}
	return defaults.ControlTimeout
}

func CheckCancelled(check runner.CancelCheck) error {
	if check != nil && check() {
		return ErrTurnCancelled
	}
	return nil
}

type LineReader struct {
	conn   net.Conn
	buffer []byte
}

func NewLineReader(conn net.Conn) *LineReader { return &LineReader{conn: conn} }

func pollDeadline(deadline time.Time, check runner.CancelCheck) time.Time {
	poll := time.Now().Add(defaults.CancelPoll)
	if check != nil && (deadline.IsZero() || poll.Before(deadline)) {
		return poll
	}
	return deadline
}

// Read preserves partial frames across timeout/cancellation boundaries and
// returns exactly one message, retaining read-ahead for the next call.
func (r *LineReader) Read(timeout *time.Duration, check runner.CancelCheck) (protocol.Message, error) {
	var deadline time.Time
	if timeout != nil {
		deadline = time.Now().Add(*timeout)
	}
	var block [readChunk]byte
	offset := 0
	for {
		if err := CheckCancelled(check); err != nil {
			return nil, err
		}
		end := bytes.IndexByte(r.buffer[offset:], '\n')
		if end >= 0 {
			n := offset + end + 1
			if n > protocol.MessageLimit {
				return nil, protocol.PoolProtocolError("Pool message exceeds the size limit")
			}
			line := r.buffer[:n]
			r.buffer = r.buffer[n:]
			return protocol.DecodeFrame(line)
		}
		offset = len(r.buffer)
		if offset >= protocol.MessageLimit {
			return nil, protocol.PoolProtocolError("Pool message exceeds the size limit")
		}
		if !deadline.IsZero() && time.Until(deadline) <= 0 {
			return nil, poolTimeout("Pool response timed out")
		}
		if err := r.conn.SetReadDeadline(pollDeadline(deadline, check)); err != nil {
			return nil, err
		}
		n, err := r.conn.Read(block[:])
		if n > 0 {
			r.buffer = append(r.buffer, block[:n]...)
			continue
		}
		if errors.Is(err, os.ErrDeadlineExceeded) {
			continue
		}
		if err == io.EOF || err == nil {
			return nil, protocol.PoolProtocolError("Pool stream closed or returned an incomplete message")
		}
		return nil, err
	}
}

// Exchange invokes beforeSend after validation and immediately before writing.
// A write error cannot prove that a request was never delivered.
func Exchange(t PoolTransport, config string, request protocol.Message, timeout time.Duration, check runner.CancelCheck, beforeSend func() error) (net.Conn, *LineReader, error) {
	if err := CheckCancelled(check); err != nil {
		return nil, nil, err
	}
	deadline := time.Now().Add(timeout)
	state, err := protocol.ReadState(config)
	if err != nil {
		return nil, nil, err
	}
	conn, err := t.Connect(config, state, max(time.Until(deadline), 0))
	if err != nil {
		return nil, nil, err
	}
	if err = send(conn, deadline, state, request, check, beforeSend); err != nil {
		conn.Close()
		return nil, nil, err
	}
	return conn, NewLineReader(conn), nil
}

func send(conn net.Conn, deadline time.Time, state, request protocol.Message, check runner.CancelCheck, beforeSend func() error) error {
	if err := CheckCancelled(check); err != nil {
		return err
	}
	if err := conn.SetWriteDeadline(deadline); err != nil {
		return err
	}
	token, ok := state["token"]
	if !ok {
		return protocol.PoolProtocolError("Invalid pool state file")
	}
	frame := protocol.Message{}
	maps.Copy(frame, request)
	frame["token"] = token
	line, err := protocol.Encode(frame)
	if err != nil {
		return err
	}
	if beforeSend != nil {
		if err := beforeSend(); err != nil {
			return err
		}
	}
	_, err = io.Copy(conn, bytes.NewReader(line))
	if err != nil {
		return err
	}
	// The startup deadline covers only the initial request. Later approvals
	// and cancellation receipts belong to the caller’s separate timeout.
	return conn.SetWriteDeadline(time.Time{})
}

// Control treats a missing or unreachable pool as stopped.
func Control(t PoolTransport, config, action string, timeout time.Duration) protocol.Message {
	timeout = min(defaults.ControlTimeout, timeout)
	deadline := time.Now().Add(timeout)
	conn, reader, err := Exchange(t, config, protocol.Message{"action": action}, timeout, nil, nil)
	if err == nil {
		defer conn.Close()
		remaining := time.Until(deadline)
		if response, err := reader.Read(&remaining, nil); err == nil {
			return response
		}
	}
	return protocol.Message{"running": false}
}

type poolTimeout string

func (e poolTimeout) Error() string { return string(e) }
func (poolTimeout) Unwrap() error   { return os.ErrDeadlineExceeded }
