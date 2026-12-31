package codexrunner

import (
	"encoding/json"
	"errors"
	"maps"
	"net"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"sync"
	"testing"
	"time"

	"bbx-go/boxes/codex_runner/client"
	"bbx-go/boxes/codex_runner/transport"
	"bbx-go/contracts/policies/guardpolicy"
	"bbx-go/contracts/ports/guard"
	"bbx-go/contracts/ports/runner"
)

func resolve(req guard.TurnSandboxRequest) (guard.TurnSandboxPolicy, error) {
	return guard.NewTurnSandboxPolicy(guard.TurnSandboxPolicy{ProfileName: req.ProfileName, PolicyID: "test", Role: req.Role, Sandbox: req.Sandbox, CWD: req.CWD, Repo: req.Repo, TurnTmp: req.TurnTmp})
}

func fixture(t *testing.T) (*CodexRunner, runner.TurnRequest) {
	t.Helper()
	fakeHome(t)
	r := withPeer(t, func(req message) message {
		if req["action"] == "status" {
			return message{"running": false}
		}
		if req["action"] != "run" || req["identity"].(message)["codex"] == nil || req["turn"].(message)["sandbox_policy"] == nil {
			return nil
		}
		return message{"frame_type": "result", "status": 0, "session_id": "s", "final": "fixed", "metrics": message{}}
	})
	r.options.SandboxResolver = resolve
	r.options.SeatbeltDeniedPaths = func(*string) (map[string]struct{}, error) { return map[string]struct{}{}, nil }
	f := r.options.Transport.(fixedTransport)
	f.start = func(lock *os.File, id message) error {
		if lock == nil || id["snapshot_root"] != r.options.SnapshotRoot {
			return errors.New("invalid identity")
		}
		return nil
	}
	r.options.Transport = f
	dir := t.TempDir()
	return r, runner.NewTurnRequest(t.Context(), dir, dir, "fixed")
}

func TestRunTurn(t *testing.T) {
	r, req := fixture(t)
	var port runner.CodexRunnerPort = r
	s := "s"
	req.SessionID = &s
	req.CancelCheck = func() bool { return true }
	cancelled, err := port.RunTurn(req, nil)
	must(t, err)
	if !reflect.DeepEqual(observed(t, cancelled), sample(t, "runnerclient")["cancelled"]) {
		t.Fatalf("cancel mismatch %+v", cancelled)
	}
	req.CancelCheck = nil
	got, err := port.RunTurn(req, nil)
	must(t, err)
	if !got.OK || got.RawText != "fixed" || *got.SessionID != "s" {
		t.Fatalf("fixed turn %+v", got)
	}
	req.Budget = &runner.BudgetEnvelope{MaxEffort: "high", MaxAttempts: 1, MaxParallel: 1, AttemptID: "attempt"}
	got, err = port.RunTurn(req, nil)
	must(t, err)
	if !got.OK || !got.StartUnknown {
		t.Fatalf("missing reservation evidence %+v", got)
	}
}

func TestRequestFailures(t *testing.T) {
	r, req := fixture(t)
	bad := req
	bad.Role = "unknown"
	if result, _ := r.RunTurn(bad, nil); result.ExitCode != 64 || result.Reason != "invalid_codex_request" {
		t.Fatal(result)
	}
	saved := r.options
	r.options.ProxyCheck = func(string, int, time.Duration) error { return errors.New("test offline") }
	if result, _ := r.RunTurn(req, nil); result.OK || result.Detail == "" {
		t.Fatal(result)
	}
	r.options = saved
	r.options.SandboxResolver = nil
	if _, err := r.prepare(req, nil); err == nil {
		t.Fatal("missing resolver")
	}
	r.options.SandboxResolver = func(guard.TurnSandboxRequest) (guard.TurnSandboxPolicy, error) { return guard.TurnSandboxPolicy{}, nil }
	if _, err := r.prepare(req, nil); err == nil {
		t.Fatal("policy mismatch")
	}
	r.options = saved
	r.options.SeatbeltDeniedPaths = func(*string) (map[string]struct{}, error) { return nil, errors.New("failed") }
	if _, err := r.prepare(req, nil); err == nil {
		t.Fatal("missing denied paths")
	}
	r.options = saved
	policy := filepath.Join(saved.ConfigDir, "approval_policy.json")
	must(t, os.Mkdir(policy, 0700))
	if _, err := r.prepare(req, nil); err == nil {
		t.Fatal("invalid policy file")
	}
	must(t, os.Remove(policy))
	bin := filepath.Join(saved.ConfigDir, "bin")
	must(t, os.WriteFile(bin, []byte("inert"), 0700))
	t.Setenv("CODEX_BIN", bin)
	if _, err := r.prepare(req, nil); err == nil {
		t.Fatal("untrusted path")
	}
	t.Setenv("CODEX_BIN", bin+"-absent")
	if _, err := r.prepare(req, nil); err == nil {
		t.Fatal("absent bin")
	}
}

func TestSandboxAndBoundaries(t *testing.T) {
	r, req := fixture(t)
	for mode, policy := range guardpolicy.GetGuardPolicy().Sandboxes {
		if !policy.PrivateTmp {
			continue
		}
		r.options.SandboxResolver = func(s guard.TurnSandboxRequest) (guard.TurnSandboxPolicy, error) {
			if s.TurnTmp == nil || !strings.HasPrefix(*s.TurnTmp, r.options.TurnTmpRoot) {
				t.Fatal(s)
			}
			return guard.TurnSandboxPolicy{}, errors.New("requested")
		}
		if _, err := r.resolveSandbox(message{"role": req.Role, "cwd": req.CWD, "repo": req.Repo, "sandbox": mode}, "fixed"); err == nil || err.Error() != "requested" {
			t.Fatal(err)
		}
		r.options.SandboxResolver = func(s guard.TurnSandboxRequest) (guard.TurnSandboxPolicy, error) {
			*s.TurnTmp = "other"
			return guard.TurnSandboxPolicy{Role: s.Role, CWD: s.CWD, Repo: s.Repo, Sandbox: s.Sandbox, ProfileName: s.ProfileName, TurnTmp: s.TurnTmp}, nil
		}
		if _, err := r.resolveSandbox(message{"role": req.Role, "cwd": req.CWD, "repo": req.Repo, "sandbox": mode}, "fixed"); err == nil {
			t.Fatal("resolver rewrote its frozen temporary directory")
		}
	}
	r.options.SandboxResolver = resolve
	r.options.SnapshotRoot = filepath.Join(t.TempDir(), "v1", "bbx-runtime")
	must(t, os.MkdirAll(r.options.SnapshotRoot, 0700))
	if result, _ := r.RunTurn(req, nil); result.Reason != "STALE_SNAPSHOT" {
		t.Fatal(result)
	}
	r.options.SnapshotRoot = t.TempDir()
	r.options.ConfigDir = filepath.Join(t.TempDir(), "not-a-directory")
	must(t, os.WriteFile(r.options.ConfigDir, nil, 0600))
	if err := r.ensure(preparedTurn{}, nil); err == nil {
		t.Fatal("insecure configuration")
	}
}

func TestPoolErrors(t *testing.T) {
	r, req := fixture(t)
	if err := r.ensure(preparedTurn{}, func() bool { return true }); !errors.Is(err, transport.ErrTurnCancelled) {
		t.Fatal(err)
	}
	gate, err := r.tryLock(transport.LaunchLock, true)
	must(t, err)
	if _, err := r.gate(time.Now(), nil); err == nil {
		t.Fatal("busy gate")
	}
	if _, err := r.gate(time.Now().Add(time.Second), func() bool { return true }); !errors.Is(err, transport.ErrTurnCancelled) {
		t.Fatal(err)
	}
	must(t, gate.Close())
	must(t, os.Chmod(gate.Name(), 0644))
	if err := r.ensure(preparedTurn{}, nil); err == nil {
		t.Fatal("wrong gate mode")
	}
	must(t, os.Chmod(gate.Name(), 0600))
	f := r.options.Transport.(fixedTransport)
	f.start = func(*os.File, message) error { return transport.ErrTurnCancelled }
	r.options.Transport = f
	if result, _ := r.RunTurn(req, nil); result.Reason != "turn_cancelled" {
		t.Fatal(result)
	}
	f.start = func(*os.File, message) error { return errors.New("unavailable") }
	r.options.Transport = f
	if result, _ := r.RunTurn(req, nil); result.Reason != "pool_unavailable" || !result.CanRetrySalvage {
		t.Fatal(result)
	}
}

type interruptPeer struct {
	fixedTransport
	dispatched                        bool
	clients                           sync.WaitGroup
	truncate, partialRead, cancelSeen bool
}
type trackedConn struct {
	net.Conn
	owner *interruptPeer
}

func (c *interruptPeer) Connect(_ string, _ message, timeout time.Duration) (net.Conn, error) {
	conn, peer := net.Pipe()
	c.clients.Go(func() {
		defer peer.Close()
		stream := transport.NewLineReader(peer)
		msg, err := stream.Read(&timeout, nil)
		if err != nil {
			return
		}
		if msg["action"] == "status" {
			json.NewEncoder(peer).Encode(message{"running": false})
			return
		}
		if msg["action"] != "run" || msg["token"] != "fixed" {
			return
		}
		if c.truncate {
			// net.Pipe cannot complete this write until the client has left Exchange
			// and started reading. Close mid-frame to exercise loss of the reply.
			_, err = peer.Write([]byte(`{"frame_type":"result"`))
			c.partialRead = err == nil
			return
		}
		// Keep the transport open until the cancellation frame arrives.
		// Closing before the request deadline is cleared tests Exchange instead.
		reply, err := stream.Read(&timeout, nil)
		c.cancelSeen = err == nil && reply["action"] == "cancel"
	})
	return &trackedConn{conn, c}, nil
}
func (c *trackedConn) Write(data []byte) (int, error) {
	n, err := c.Conn.Write(data)
	var msg message
	if err == nil && json.Unmarshal(data, &msg) == nil && msg["action"] == "run" {
		c.owner.dispatched = true
	}
	return n, err
}

func TestInterruptedAfterSend(t *testing.T) {
	r, req := fixture(t)
	f := r.options.Transport.(fixedTransport)
	interrupted := &interruptPeer{fixedTransport: f, truncate: true}
	r.options.Transport = interrupted
	result, err := r.RunTurn(req, nil)
	interrupted.clients.Wait()
	must(t, err)
	if !interrupted.partialRead || result.Reason != "pool_unavailable" || !result.StopUnconfirmed {
		t.Fatalf("reply read=%t, result=%+v", interrupted.partialRead, result)
	}
	peer := &interruptPeer{fixedTransport: f}
	r.options.Transport = peer
	req.CancelCheck = func() bool { return peer.dispatched }
	result, err = r.RunTurn(req, nil)
	peer.clients.Wait()
	must(t, err)
	if result.Reason != "turn_cancelled" || !result.StopUnconfirmed {
		t.Fatal(result)
	}
	if !peer.cancelSeen {
		t.Fatal("peer closed before cancellation")
	}
	must(t, os.Remove(filepath.Join(r.options.ConfigDir, "pool-state.json")))
	if result, err := r.run(preparedTurn{}, runner.TurnRequest{}, &client.StartReport{}); err == nil || result.OK {
		t.Fatal(result)
	}
}

func TestRotate(t *testing.T) {
	for _, tc := range []struct {
		name  string
		reply message
		after int
		want  string
	}{
		{"invalid", message{"running": true}, 0, "pid"},
		{"current", message{"running": true, "pid": os.Getpid(), "codex": "fixed"}, 0, ""},
		{"retiring", message{"running": true, "pid": os.Getpid()}, 0, "pid"},
		{"waiting", message{"stopping": true, "pid": os.Getpid()}, 0, "draining"},
		{"before", message{}, 1, "cancel"},
		{"stop", message{"running": true, "pid": os.Getpid()}, 2, "cancel"},
		{"launch", message{"running": false}, 2, "cancel"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			r := withPeer(t, func(req message) message {
				if req["action"] == "stop" {
					return message{"running": true}
				}
				return maps.Clone(tc.reply)
			})
			n := 0
			check := func() bool { n++; return n == tc.after }
			err := r.rotate(preparedTurn{identity: message{"codex": "fixed"}}, check, time.Now().Add(150*time.Millisecond))
			if tc.want == "" && err != nil || tc.want != "" && (err == nil || !strings.Contains(err.Error(), tc.want)) {
				t.Fatalf("got %v, want %q", err, tc.want)
			}
		})
	}
	r := local(t, options(t))
	must(t, os.Mkdir(filepath.Join(r.options.ConfigDir, transport.Lock), 0700))
	if err := r.rotate(preparedTurn{}, nil, time.Now().Add(time.Second)); err == nil {
		t.Fatal("bad pool lock")
	}
}
