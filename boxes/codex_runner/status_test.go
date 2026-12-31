package codexrunner

import (
	"encoding/json"
	"errors"
	"maps"
	"net"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"testing"
	"time"

	"bbx-go/boxes/codex_runner/apphold"
	"bbx-go/boxes/codex_runner/protocol"
	"bbx-go/boxes/codex_runner/transport"
	"bbx-go/contracts/ports/runner"
	"bbx-go/contracts/primitives/jsonstrict"
)

func must(t *testing.T, err error) {
	t.Helper()
	if err != nil {
		t.Fatal(err)
	}
}

type fixedTransport struct {
	handler func(message) message
	start   func(*os.File, message) error
}

func (f fixedTransport) Launch(_ string, lock *os.File, id message, _ map[string]string, _ time.Time, _ []string, _ runner.CancelCheck) error {
	if f.start == nil {
		return errors.New("unexpected launch")
	}
	return f.start(lock, id)
}
func (f fixedTransport) Connect(string, message, time.Duration) (net.Conn, error) {
	left, right := net.Pipe()
	go func() {
		defer right.Close()
		req, err := transport.NewLineReader(right).Read(nil, nil)
		if err != nil {
			return
		}
		response := f.handler(req)
		if response == nil {
			return
		}
		data, err := protocol.Encode(response)
		if err == nil {
			right.Write(data)
		}
	}()
	return left, nil
}

func options(t *testing.T) RunnerOptions {
	t.Helper()
	config := t.TempDir()
	must(t, os.Chmod(config, 0700))
	return RunnerOptions{ConfigDir: config, SnapshotRoot: t.TempDir(), TurnTmpRoot: t.TempDir(), ProxyCheck: func(string, int, time.Duration) error { return nil }}
}

func local(t *testing.T, opts RunnerOptions) *CodexRunner {
	t.Helper()
	r, err := New(opts)
	must(t, err)
	return r
}

func withPeer(t *testing.T, handler func(message) message) *CodexRunner {
	t.Helper()
	opts := options(t)
	opts.Transport = fixedTransport{handler: handler}
	must(t, os.WriteFile(filepath.Join(opts.ConfigDir, "pool-state.json"), []byte("{\"token\":\"fixed\"}\n"), 0600))
	return local(t, opts)
}

func sample(t *testing.T, name string) message {
	t.Helper()
	raw, err := os.ReadFile("../../tests/fixtures/" + name + ".json")
	must(t, err)
	doc, err := jsonstrict.Decode(raw)
	must(t, err)
	return doc.(message)["cases"].([]any)[0].(message)
}
func observed(t *testing.T, v any) any {
	t.Helper()
	data, err := json.Marshal(v)
	must(t, err)
	decoded, err := jsonstrict.Decode(data)
	must(t, err)
	return decoded
}

func poolStatus() message {
	return message{"running": true, "stopping": false, "pid": os.Getpid(), "pool_instance_id": "pool", "snapshot_root": "/snapshot",
		"recent_tok_per_sec": 2.25, "cache_hit_rate": 1, "active_turns": 1, "live_turns": []any{message{"turn_id": "t"}},
		"active_sandboxes": []any{message{"cwd": "/b", "turn_tmp": nil}, message{"cwd": "/a", "turn_tmp": "/tmp/turn"}, message{"cwd": "/b", "turn_tmp": nil}}}
}

func TestRunnerStatus(t *testing.T) {
	c := sample(t, "runnerstatus")
	r := local(t, options(t))
	pool, err := r.ReadPoolLiveStatus()
	must(t, err)
	cows, err := r.ActiveCOWPaths()
	must(t, err)
	if !reflect.DeepEqual(observed(t, pool), c["pool"]) || !reflect.DeepEqual(observed(t, cows), c["cows"]) {
		t.Fatal(pool, cows)
	}
	r = withPeer(t, func(req message) message {
		if req["token"] != "fixed" || req["action"] != "status" {
			return nil
		}
		return poolStatus()
	})
	pool, err = r.ReadPoolLiveStatus()
	must(t, err)
	cows, err = r.ActiveCOWPaths()
	must(t, err)
	if !pool.Running || pool.ActiveTurns != 1 || *pool.RecentTokPerSec != 2.25 || !slices.Equal(cows, []string{"/a", "/b"}) {
		t.Fatal(pool, cows)
	}
}

func TestLostPool(t *testing.T) {
	r := local(t, options(t))
	lock, err := r.tryLock(transport.Lock, true)
	must(t, err)
	pool, err := r.ReadPoolLiveStatus()
	must(t, err)
	if pool.Reachable || pool.Error != "pool_unreachable" {
		t.Fatal(pool)
	}
	if cows, _ := r.ActiveCOWPaths(); cows != nil {
		t.Fatal("reclaimed with live lock")
	}
	must(t, lock.Close())
	if _, err := r.ReadPoolLiveStatus(); err != nil {
		t.Fatal(err)
	}
	app, err := apphold.Hold(r.options.ConfigDir, time.Now().Add(time.Second))
	must(t, err)
	if cows, _ := r.ActiveCOWPaths(); cows != nil {
		t.Fatal("reclaimed with running app")
	}
	must(t, app.Close())
	if cows, _ := r.ActiveCOWPaths(); cows == nil {
		t.Fatal("did not observe release")
	}
	must(t, os.Chmod(filepath.Join(r.options.ConfigDir, transport.Lock), 0644))
	if _, err := r.tryLock(transport.Lock, false); err == nil {
		t.Fatal("wrong mode")
	}
	if err := claimLock(lock, lock.Name()); err == nil {
		t.Fatal("closed lock")
	}
	bad := withPeer(t, func(message) message { return message{"running": "unknown"} })
	if cows, _ := bad.ActiveCOWPaths(); cows != nil {
		t.Fatal("ambiguous status")
	}
}

func TestRejectBadStatus(t *testing.T) {
	for key, bad := range map[string]any{"pid": 0, "live_turns": []any{1}, "active_turns": 2, "recent_tok_per_sec": -1, "cache_hit_rate": 2, "active_sandboxes": []any{message{"cwd": "x"}}} {
		status := maps.Clone(poolStatus())
		status[key] = bad
		if paths := sandboxPaths(status); paths != nil {
			t.Errorf("invalid %s accepted %+v", key, paths)
		}
	}
}

func fakeHome(t *testing.T) {
	t.Helper()
	dir := t.TempDir()
	bin, err := os.Executable()
	must(t, err)
	t.Setenv("HOME", dir)
	t.Setenv("CODEX_HOME", dir)
	t.Setenv("CODEX_BIN", bin)
	t.Setenv("BBX_PROXY_HOST", "127.0.0.1")
	t.Setenv("BBX_PROXY_PORT", "8080")
}

func TestProbeDefaults(t *testing.T) {
	fakeHome(t)
	r := local(t, RunnerOptions{ProxyCheck: func(string, int, time.Duration) error { return errors.New("offline") }})
	if r.options.TurnTmpRoot == "" || r.options.SnapshotRoot == "" || r.options.ConfigDir == "" {
		t.Fatal("missing paths")
	}
	status, err := r.Probe()
	must(t, err)
	if status.OK || status.ProxyOK || status.Detail == "" {
		t.Fatal(status)
	}
	known := local(t, options(t))
	status, err = known.Probe()
	must(t, err)
	if !status.OK || status.CodexBin == "" || status.Pool == nil {
		t.Fatal(status)
	}
}

func TestRelativeRoot(t *testing.T) {
	path := t.TempDir()
	t.Chdir(path)
	r := local(t, RunnerOptions{ConfigDir: "relative", SnapshotRoot: "fixed", TurnTmpRoot: "temp"})
	if r.options.ConfigDir != filepath.Join(path, "relative") {
		t.Fatal(r.options.ConfigDir)
	}
}
