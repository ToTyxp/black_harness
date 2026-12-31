package client

import (
	"bufio"
	"bytes"
	"encoding/json"
	"errors"
	"io"
	"math"
	"net"
	"os"
	"reflect"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"bbx-go/boxes/codex_runner/protocol"
	"bbx-go/boxes/codex_runner/transport"
	"bbx-go/contracts/ports/guard"
	"bbx-go/contracts/ports/runner"
)

type msg = protocol.Message

func address[T any](v T) *T { return &v }

type recorder struct {
	net.Conn
	in            bytes.Buffer
	sent          bytes.Buffer
	short, closed bool
}

func (c *recorder) Read(p []byte) (int, error) { return c.in.Read(p) }
func (c *recorder) Write(p []byte) (int, error) {
	if c.short {
		return 0, nil
	}
	return c.sent.Write(p)
}
func (c *recorder) Close() error                     { c.closed = true; return nil }
func (c *recorder) SetReadDeadline(time.Time) error  { return nil }
func (c *recorder) SetWriteDeadline(time.Time) error { return nil }
func (c *recorder) messages(t *testing.T) []msg {
	t.Helper()
	items := []msg{}
	reader := bufio.NewReader(&c.sent)
	for {
		m, err := protocol.ReadFrame(reader)
		if errors.Is(err, io.EOF) {
			return items
		}
		if err != nil {
			t.Fatal(err)
		}
		items = append(items, m)
	}
}

func scripted(t *testing.T, frames ...msg) *recorder {
	t.Helper()
	c := new(recorder)
	for _, f := range frames {
		if err := json.NewEncoder(&c.in).Encode(f); err != nil {
			t.Fatal(err)
		}
	}
	return c
}

func TestClientSession(t *testing.T) {
	data, err := os.ReadFile("../../../tests/fixtures/clientsession.json")
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Baseline string
		Cases    []struct {
			Name, Error            string
			Messages               []msg
			Expected               any
			Lease, Cancel, Reserve bool
			Pending                *string
		}
	}
	if err := json.Unmarshal(data, &fixture); err != nil {
		t.Fatal(err)
	}
	if len(fixture.Cases) == 0 || fixture.Baseline != "34b70c13aa33e8052f001f2d97695b91aea87f88" {
		t.Fatal("missing fixed session cases")
	}
	for _, tc := range fixture.Cases {
		t.Run(tc.Name, func(t *testing.T) {
			conn := scripted(t, tc.Messages...)
			session := New(conn, "/config", nil, time.Second)
			defer session.Close()
			req := runner.TurnRequest{CancelCheck: func() bool { return tc.Cancel }}
			if tc.Lease {
				req.LeaseID = address("lease")
				req.Generation = address(1)
			}
			if tc.Reserve {
				req.Budget = &runner.BudgetEnvelope{AttemptID: "a"}
				req.ReserveAttempt = func(previous string) (string, error) {
					if previous != "a" {
						t.Fatalf("wrong reservation: %q", previous)
					}
					return "next", nil
				}
			}
			starts := StartReport{Dispatched: true, Pending: tc.Pending, Confirmed: []string{}}
			reply, err := session.Receive(transport.NewLineReader(conn), req, &starts, guard.TurnSandboxPolicy{})
			if tc.Error != "" {
				if err == nil || err.Error() != tc.Error || reply != nil {
					t.Fatalf("got %v %v, want %s", reply, err, tc.Error)
				}
				return
			}
			if err != nil {
				t.Fatal(err)
			}
			bytes, err := json.Marshal(msg{"reply": reply, "sent": conn.messages(t), "starts": starts})
			if err != nil {
				t.Fatal(err)
			}
			var got any
			if err := json.Unmarshal(bytes, &got); err != nil || !reflect.DeepEqual(got, tc.Expected) {
				t.Fatalf("got %s, want %v: %v", bytes, tc.Expected, err)
			}
		})
	}
}

func TestInterruptedEvidence(t *testing.T) {
	req := runner.TurnRequest{SessionID: address("original")}
	starts := StartReport{}
	metrics := msg{"kept": true}
	r := starts.Interrupted(req, 75, "pool_unavailable", "gone", metrics)
	metrics["kept"] = false
	if !r.CanRetrySalvage || r.Metrics["kept"] != true || *r.SessionID != "original" || r.StartUnknown || r.StopUnconfirmed {
		t.Fatalf("bad unstarted result: %+v", r)
	}
	starts = StartReport{Dispatched: true, Pending: address("attempt"), Confirmed: []string{"prev"}, Binding: &runner.PoolBinding{
		PoolInstanceID: "pool", ThreadID: address("thread"), TurnID: address("turn"),
	}}
	r = starts.Interrupted(req, 130, "turn_cancelled", "unknown", nil)
	starts.Confirmed[0] = "new"
	*starts.Binding.ThreadID = "mutation"
	if r.CanRetrySalvage || !r.StartUnknown || !r.StopUnconfirmed || *r.SessionID != "thread" || *r.PoolInstanceID != "pool" || *r.TurnID != "turn" || !slices.Equal(r.StartedAttemptIDs, []string{"prev"}) {
		t.Fatalf("lost start evidence: %+v", r)
	}
}

func TestCallbacks(t *testing.T) {
	start := msg{"frame_type": "started_attempt", "started_attempt_id": "a", "pool_binding": msg{"lease_id": "lease", "generation": 1, "pool_instance_id": "pool", "thread_id": "thread", "turn_id": "turn"}}
	req := runner.TurnRequest{LeaseID: address("lease"), Generation: address(1)}
	starts := StartReport{}
	if err := starts.confirm(req, start); err == nil || err.Error() != "Invalid start confirmation" {
		t.Fatalf("unreserved start: %v", err)
	}
	starts.Pending = address("a")
	var calls []string
	req.OnPoolBinding = func(b runner.PoolBinding) error {
		calls = append(calls, *b.ThreadID)
		*b.ThreadID = "changed"
		return nil
	}
	req.ConfirmStart = func(id string) error { calls = append(calls, id); return nil }
	if err := starts.confirm(req, start); err != nil || !slices.Equal(calls, []string{"thread", "a"}) || *starts.Binding.ThreadID != "thread" {
		t.Fatalf("binding order: %v %v", calls, err)
	}
	fail := errors.New("binding failed")
	req.OnPoolBinding = func(runner.PoolBinding) error { return fail }
	starts.Pending = address("a")
	if err := starts.confirm(req, start); !errors.Is(err, fail) || len(calls) != 2 {
		t.Fatalf("unrecorded start confirmed: %v", err)
	}
	req.Budget = &runner.BudgetEnvelope{}
	req.ReserveAttempt = func(string) (string, error) { return "unauthorized", fail }
	conn := scripted(t)
	s := New(conn, "", nil, time.Second)
	defer s.Close()
	if err := s.reserve(req, &starts, msg{"reserve_attempt": "a", "approval_id": 1}); err != nil {
		t.Fatal(err)
	}
	reply := conn.messages(t)[0]
	if starts.Pending != nil || starts.Binding == nil || reply["result"].(msg)["attempt_id"] != nil {
		t.Fatal("approved failed reservation")
	}
}

func TestApprovalCallbacks(t *testing.T) {
	for _, failed := range []bool{true, false} {
		client, peer := net.Pipe()
		t.Cleanup(func() { client.Close(); peer.Close() })
		if err := peer.SetDeadline(time.Now().Add(3 * time.Second)); err != nil {
			t.Fatal(err)
		}
		handler := func(req guard.RPCApprovalRequest) (guard.RPCApprovalDecision, error) {
			if req.Method != guard.RPCCommandApproval || !req.Readonly || req.ConfigDir != "/config" || req.CWD != "/checkout" || req.Repo != "/repo" || req.TurnTmp != "/tmp/fixed" || req.Role != "exec" || req.SandboxPolicy == nil || req.Params["command"] != "check" {
				return guard.RPCApprovalDecision{}, errors.New("bad request")
			}
			req.SandboxPolicy.WritableRoots[0] = "not permitted"
			if failed {
				return guard.RPCApprovalDecision{}, errors.New("approval failed")
			}
			return guard.RPCApprovalDecision{Accept: true, Rule: "confirmed"}, nil
		}
		s := New(client, "/config", handler, time.Second)
		policy := guard.TurnSandboxPolicy{Sandbox: "readonly", Role: "exec", CWD: "/checkout", Repo: "/repo", TurnTmp: address("/tmp/fixed"), WritableRoots: []string{"original"}}
		done := make(chan error, 1)
		go func() {
			reply, err := s.Receive(transport.NewLineReader(client), runner.TurnRequest{}, &StartReport{}, policy)
			if err == nil && reply["status"] != 0 {
				err = errors.New("missing terminal status")
			}
			done <- err
		}()
		if err := json.NewEncoder(peer).Encode(msg{"frame_type": "approval", "approval_id": 2, "method": guard.RPCCommandApproval, "params": msg{"command": "check"}}); err != nil {
			t.Fatal(err)
		}
		frame, err := protocol.ReadFrame(bufio.NewReader(peer))
		if err != nil {
			t.Fatal(err)
		}
		rule := "confirmed"
		if failed {
			rule = "guard:rpc.callback_error"
		}
		if frame["accepted"] != !failed || frame["rule"] != rule || frame["approval_id"] != 2 {
			t.Fatalf("wrong callback: %v", frame)
		}
		if err := json.NewEncoder(peer).Encode(msg{"frame_type": "result", "status": 0}); err != nil {
			t.Fatal(err)
		}
		if err := <-done; err != nil {
			t.Fatal(err)
		}
		s.Close()
		if policy.WritableRoots[0] != "original" {
			t.Fatal("approval mutated caller policy")
		}
	}
}

func TestCallbackAfterClose(t *testing.T) {
	conn := scripted(t)
	waiting, release := make(chan struct{}), make(chan struct{})
	s := New(conn, "", func(guard.RPCApprovalRequest) (guard.RPCApprovalDecision, error) {
		close(waiting)
		<-release
		return guard.RPCApprovalDecision{Accept: true}, nil
	}, time.Second)
	request := msg{"method": guard.RPCFileChangeApproval, "params": msg{}, "approval_id": 1}
	if err := s.approve(request, guard.TurnSandboxPolicy{}); err != nil {
		t.Fatal(err)
	}
	<-waiting
	s.Close()
	if err := s.approve(request, guard.TurnSandboxPolicy{}); err != nil {
		t.Fatal(err)
	}
	close(release)
	<-s.workers[0]
	if conn.sent.Len() != 0 || len(s.workers) != 1 {
		t.Fatal("approval emitted after the turn ended")
	}
}

func TestCancellationFailure(t *testing.T) {
	for _, frame := range []msg{
		nil,
		{"frame_type": "other"},
		{"frame_type": "result"},
		{"frame_type": "result", "status": 0, "metrics": false},
	} {
		conn := scripted(t, frame)
		s := New(conn, "", nil, time.Second)
		req := runner.TurnRequest{CancelCheck: func() bool { return true }}
		starts := StartReport{Dispatched: true, Pending: address("a")}
		_, err := s.Receive(transport.NewLineReader(conn), req, &starts, guard.TurnSandboxPolicy{TurnTmp: address(t.TempDir())})
		var stopped *CancelUnconfirmed
		if !errors.As(err, &stopped) || !strings.Contains(stopped.Error(), "Stop unconfirmed") || stopped.Result.ExitCode != 130 || !stopped.Result.StartUnknown || !stopped.Result.StopUnconfirmed || stopped.Result.Metrics["turn_tmp_retained"] != true {
			t.Fatalf("missing cancellation uncertainty: %v", err)
		}
		s.Close()
	}
	conn := scripted(t)
	s := New(conn, "", nil, 0)
	_, err := s.cancelTurn(transport.NewLineReader(conn), runner.TurnRequest{}, &StartReport{}, guard.TurnSandboxPolicy{})
	if err == nil || !strings.Contains(err.Error(), "timed out") {
		t.Fatalf("no deadline: %v", err)
	}
}

func TestConnectionErrors(t *testing.T) {
	conn := scripted(t)
	s := New(conn, "", nil, time.Second)
	if _, err := s.Receive(transport.NewLineReader(conn), runner.TurnRequest{}, &StartReport{}, guard.TurnSandboxPolicy{}); err == nil {
		t.Fatal("missing EOF")
	}
	if err := s.reply(msg{"x": math.Inf(1)}, false); err == nil {
		t.Fatal("accepted nonfinite frame")
	}
	conn.short = true
	if err := s.Send([]byte("x"), false); !errors.Is(err, io.ErrShortWrite) {
		t.Fatalf("short write: %v", err)
	}
	if err := s.approve(msg{"method": guard.RPCFileChangeApproval, "params": msg{}, "approval_id": 1}, guard.TurnSandboxPolicy{}); err != nil || !conn.closed {
		t.Fatalf("approval write error left stream open: %v", err)
	}
}

type blockedSend struct {
	net.Conn
	begun chan struct{}
	once  sync.Once
}

func (c *blockedSend) Write(b []byte) (int, error) {
	c.once.Do(func() { close(c.begun) })
	return c.Conn.Write(b)
}

func TestBlockedClientWrite(t *testing.T) {
	for _, name := range []string{"cancel_frame", "previous_frame", "close"} {
		t.Run(name, func(t *testing.T) {
			left, right := net.Pipe()
			defer left.Close()
			defer right.Close()
			c := &blockedSend{Conn: left, begun: make(chan struct{})}
			s := New(c, "", nil, 25*time.Millisecond)
			writing := make(chan error, 1)
			if name != "cancel_frame" {
				go func() { writing <- s.Send([]byte("unfinished"), false) }()
				<-c.begun
			}
			done := make(chan error, 1)
			go func() {
				if name == "close" {
					s.Close()
					done <- nil
					return
				}
				_, err := s.cancelTurn(transport.NewLineReader(c), runner.TurnRequest{}, &StartReport{Dispatched: true}, guard.TurnSandboxPolicy{})
				done <- err
			}()
			select {
			case err := <-done:
				if name != "close" {
					var interrupted *CancelUnconfirmed
					if !errors.As(err, &interrupted) || !interrupted.Result.StopUnconfirmed || interrupted.Result.Phase != "turn" || interrupted.Result.CanReleaseCheckout() {
						t.Fatalf("unknown stop discarded: %v", err)
					}
				}
			case <-time.After(time.Second):
				t.Fatal("unread connection blocked shutdown")
			}
			if name != "cancel_frame" {
				if err := <-writing; !errors.Is(err, os.ErrDeadlineExceeded) {
					t.Fatalf("pending write: %v", err)
				}
			}
		})
	}
}

func TestInterruptedDefaults(t *testing.T) {
	result := (&StartReport{}).Interrupted(runner.TurnRequest{}, 75, "pool_unavailable", "", nil)
	if result.Phase != "turn" || result.Assumptions == nil || result.Reads == nil || result.Edits == nil || result.StartedAttemptIDs == nil || result.Metrics == nil {
		t.Fatalf("incomplete empty turn: %#v", result)
	}
}

func TestCancelOnClosedConnection(t *testing.T) {
	left, right := net.Pipe()
	defer left.Close()
	if err := right.Close(); err != nil {
		t.Fatal(err)
	}
	s := New(left, "", nil, time.Second)
	_, err := s.cancelTurn(transport.NewLineReader(left), runner.TurnRequest{}, &StartReport{Dispatched: true}, guard.TurnSandboxPolicy{})
	var unknown *CancelUnconfirmed
	if !errors.As(err, &unknown) || !unknown.Result.StopUnconfirmed || unknown.Result.ExitCode != 130 {
		t.Fatalf("closed connection lost cancellation evidence: %v", err)
	}
}
