// Package client handles callbacks and cancellation for a single pool turn.
package client

import (
	"errors"
	"io"
	"maps"
	"net"
	"os"
	"slices"
	"strings"
	"sync"
	"time"
	"unicode"

	"bbx-go/boxes/codex_runner/defaults"
	"bbx-go/boxes/codex_runner/protocol"
	"bbx-go/boxes/codex_runner/transport"
	"bbx-go/contracts/ports/guard"
	"bbx-go/contracts/ports/runner"
)

type StartReport struct {
	Dispatched bool                `json:"dispatched"`
	Pending    *string             `json:"pending"`
	Confirmed  []string            `json:"confirmed"`
	Binding    *runner.PoolBinding `json:"binding"`
}

func cloneString(s *string) *string {
	if s == nil {
		return nil
	}
	v := *s
	return &v
}

// Interrupted distinguishes a lost reservation from an unconfirmed stop.
func (s *StartReport) Interrupted(req runner.TurnRequest, exitCode int, reason, detail string, metrics protocol.Message) runner.TurnResult {
	// The empty result has no edits or reads to reject. The port supplies the
	// canonical phase and empty collections before we attach start evidence.
	result, _ := runner.NewTurnResult(runner.TurnResult{})
	result.ExitCode, result.SessionID = exitCode, cloneString(req.SessionID)
	result.Reason, result.Detail = reason, detail
	result.StartedAttemptIDs = append(result.StartedAttemptIDs, s.Confirmed...)
	result.StartUnknown, result.StopUnconfirmed = s.Pending != nil, s.Dispatched
	result.CanRetrySalvage = !s.Dispatched && reason == "pool_unavailable" && s.Pending == nil && len(s.Confirmed) == 0
	maps.Copy(result.Metrics, metrics)
	if b := s.Binding; b != nil {
		result.PoolInstanceID = cloneString(&b.PoolInstanceID)
		result.SessionID = cloneString(b.ThreadID)
		result.TurnID = cloneString(b.TurnID)
	}
	return result
}

type CancelUnconfirmed struct{ Result runner.TurnResult }

func (e *CancelUnconfirmed) Error() string { return e.Result.Detail }

type ClientSession struct {
	conn          net.Conn
	configDir     string
	approval      runner.ApprovalHandler
	cancelTimeout time.Duration
	mu            sync.Mutex
	closing       bool
	workers       []chan struct{}
}

func New(conn net.Conn, configDir string, approval runner.ApprovalHandler, cancelTimeout time.Duration) *ClientSession {
	return &ClientSession{conn: conn, configDir: configDir, approval: approval, cancelTimeout: cancelTimeout}
}

// Send serializes a whole frame. Cancellation seals the connection for writes.
func (s *ClientSession) Send(frame []byte, closing bool) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.closing {
		return nil
	}
	s.closing = closing
	n, err := s.conn.Write(frame)
	if err == nil && n != len(frame) {
		return io.ErrShortWrite
	}
	return err
}

// Apply deadlines before taking the write lock: a peer that stopped reading
// may already be blocking a callback in Write. A failed deadline cannot bound
// an outstanding write, so end that unusable connection.
func (s *ClientSession) boundWrites(deadline time.Time) error {
	if err := s.conn.SetWriteDeadline(deadline); err != nil {
		s.conn.Close()
		return err
	}
	return nil
}

// Close gives callbacks a shared grace period. The caller owns the connection.
func (s *ClientSession) Close() {
	s.boundWrites(time.Now())
	s.mu.Lock()
	s.closing = true
	workers := s.workers
	s.mu.Unlock()
	timer := time.NewTimer(defaults.CancelPoll)
	defer timer.Stop()
	for _, done := range workers {
		select {
		case <-done:
		case <-timer.C:
			return
		}
	}
}

func validIdentity(text string) bool {
	return strings.TrimFunc(text, func(r rune) bool { return unicode.IsSpace(r) || r >= '\x1c' && r <= '\x1f' }) != ""
}

func parseBinding(raw any, req runner.TurnRequest) (runner.PoolBinding, error) {
	data, _ := raw.(protocol.Message)
	if !protocol.ValidLease(data["lease_id"], data["generation"]) || req.Generation == nil || data["lease_id"] != *req.LeaseID || data["generation"] != *req.Generation {
		return runner.PoolBinding{}, errors.New("Mismatched lease in start confirmation")
	}
	pool, _ := data["pool_instance_id"].(string)
	thread, _ := data["thread_id"].(string)
	turn, _ := data["turn_id"].(string)
	if len(data) != 5 || !validIdentity(pool) || !validIdentity(thread) || !validIdentity(turn) {
		return runner.PoolBinding{}, errors.New("Invalid pool binding")
	}
	return runner.PoolBinding{PoolInstanceID: pool, ThreadID: &thread, TurnID: &turn, LeaseID: *req.LeaseID, Generation: *req.Generation}, nil
}

func (s *StartReport) confirm(req runner.TurnRequest, message protocol.Message) error {
	attempt, _ := message["started_attempt_id"].(string)
	if s.Pending == nil || attempt == "" || attempt != *s.Pending {
		return errors.New("Invalid start confirmation")
	}
	s.Confirmed = append(s.Confirmed, attempt)
	s.Pending = nil
	if req.LeaseID != nil {
		binding, err := parseBinding(message["pool_binding"], req)
		if err != nil {
			return err
		}
		s.Binding = &binding
		if req.OnPoolBinding != nil {
			copy := binding
			copy.ThreadID, copy.TurnID = cloneString(binding.ThreadID), cloneString(binding.TurnID)
			if err := req.OnPoolBinding(copy); err != nil {
				return err
			}
		}
	}
	if req.ConfirmStart != nil {
		return req.ConfirmStart(attempt)
	}
	return nil
}

func (s *ClientSession) reply(message protocol.Message, closing bool) error {
	data, err := protocol.Encode(message)
	if err != nil {
		return err
	}
	return s.Send(data, closing)
}

func (s *ClientSession) reserve(req runner.TurnRequest, starts *StartReport, message protocol.Message) error {
	var id any
	if previous, ok := message["reserve_attempt"].(string); ok && req.Budget != nil && req.ReserveAttempt != nil {
		if next, err := req.ReserveAttempt(previous); err == nil {
			starts.Binding = nil
			starts.Pending = &next
			id = next
		}
	}
	return s.reply(protocol.Message{"frame_type": "reserve_attempt", "approval_id": message["approval_id"], "result": protocol.Message{"attempt_id": id}}, false)
}

func (s *ClientSession) approvalReply(policy guard.TurnSandboxPolicy, method string, params protocol.Message, id any) {
	rule := "guard:rpc.no_handler"
	var decision *guard.RPCApprovalDecision
	if s.approval != nil {
		var tmp string
		if policy.TurnTmp != nil {
			tmp = *policy.TurnTmp
		}
		choice, err := s.approval(guard.RPCApprovalRequest{
			Method: method, Params: params, CWD: policy.CWD, Repo: policy.Repo, Readonly: policy.Sandbox == "readonly",
			ConfigDir: s.configDir, Role: policy.Role, Sandbox: policy.Sandbox, TurnTmp: tmp, SandboxPolicy: &policy,
		})
		if err != nil {
			rule = "guard:rpc.callback_error"
		} else {
			decision = &choice
			rule = choice.Rule
		}
	}
	frame := protocol.Message{"frame_type": "approval", "approval_id": id, "result": protocol.ApprovalPayload(method, params, decision), "accepted": decision != nil && decision.Accept, "rule": rule}
	if err := s.reply(frame, false); err != nil {
		s.conn.Close()
	}
}

// A slow approval must not block the receiver from observing cancellation.
func (s *ClientSession) approve(message protocol.Message, policy guard.TurnSandboxPolicy) error {
	method, _ := message["method"].(string)
	params, ok := message["params"].(protocol.Message)
	if !guard.IsRPCApprovalMethod(method) || !ok {
		return errors.New("Invalid approval request from pool")
	}
	id := message["approval_id"]
	if s.approval == nil {
		s.approvalReply(policy, method, params, id)
		return nil
	}
	done := make(chan struct{})
	s.mu.Lock()
	if s.closing {
		s.mu.Unlock()
		return nil
	}
	s.workers = append(s.workers, done)
	s.mu.Unlock()
	policy.TurnTmp = cloneString(policy.TurnTmp)
	policy.Filesystem = maps.Clone(policy.Filesystem)
	policy.EnvSet = maps.Clone(policy.EnvSet)
	policy.WritableRoots = slices.Clone(policy.WritableRoots)
	policy.DeniedRoots = slices.Clone(policy.DeniedRoots)
	go func() {
		defer close(done)
		s.approvalReply(policy, method, params, id)
	}()
	return nil
}

func (s *ClientSession) Receive(stream *transport.LineReader, req runner.TurnRequest, starts *StartReport, policy guard.TurnSandboxPolicy) (protocol.Message, error) {
	for {
		message, err := stream.Read(nil, req.CancelCheck)
		if errors.Is(err, transport.ErrTurnCancelled) {
			return s.cancelTurn(stream, req, starts, policy)
		}
		if err != nil {
			return nil, err
		}
		kind, err := protocol.TurnFrameType(message)
		if err != nil {
			return nil, err
		}
		switch kind {
		case "started_attempt":
			err = starts.confirm(req, message)
		case "reserve_attempt":
			err = s.reserve(req, starts, message)
		case "result":
			return message, nil
		default:
			err = s.approve(message, policy)
		}
		if err != nil {
			return nil, err
		}
	}
}

func (s *ClientSession) cancelTurn(stream *transport.LineReader, req runner.TurnRequest, starts *StartReport, policy guard.TurnSandboxPolicy) (protocol.Message, error) {
	deadline := time.Now().Add(s.cancelTimeout)
	err := s.boundWrites(deadline)
	if err == nil {
		err = s.reply(protocol.Message{"action": "cancel"}, true)
	}
	if err == nil {
		var reply protocol.Message
		reply, err = cancelReceipt(stream, deadline)
		if err == nil {
			return reply, nil
		}
	}
	metrics := protocol.Message{}
	if policy.TurnTmp != nil {
		if stat, e := os.Stat(*policy.TurnTmp); e == nil && stat.IsDir() {
			metrics["turn_tmp_retained"] = true
		}
	}
	result := starts.Interrupted(req, 130, "turn_cancelled", "Stop unconfirmed: "+err.Error(), metrics)
	return nil, &CancelUnconfirmed{Result: result}
}

func cancelReceipt(stream *transport.LineReader, deadline time.Time) (protocol.Message, error) {
	for {
		remaining := time.Until(deadline)
		if remaining <= 0 {
			return nil, errors.New("Pool cancellation timed out")
		}
		reply, err := stream.Read(&remaining, nil)
		if err != nil {
			return nil, err
		}
		kind, err := protocol.TurnFrameType(reply)
		if err != nil {
			return nil, err
		}
		if kind != "result" {
			continue
		}
		// TurnFrameType checks status. A racing success is not a partial draft.
		if reply["status"] == 0 {
			reply["final"] = ""
			if raw, exists := reply["metrics"]; exists {
				metrics, valid := raw.(protocol.Message)
				if !valid {
					return nil, errors.New("Invalid cancellation metrics")
				}
				metrics["partial_output_bytes"] = 0
			}
		}
		reply["status"], reply["reason"] = 130, "turn_cancelled"
		return reply, nil
	}
}
