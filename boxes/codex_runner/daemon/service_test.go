package daemon

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"net"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"bbx-go/boxes/codex_runner/defaults"
	"bbx-go/boxes/codex_runner/protocol"
	"bbx-go/boxes/codex_runner/stops"
	"bbx-go/boxes/codex_runner/transport"
	"bbx-go/vocab"
)

const startup = "{\"proxy\":{\"env\":\"synthetic\"},\"denied_paths\":[\"blocked\"]}\n"

func isolated(t *testing.T) {
	t.Helper()
	home := t.TempDir()
	t.Setenv("HOME", home)
	t.Setenv("CODEX_HOME", filepath.Join(home, "source"))
	t.Chdir(home)
	if err := os.Mkdir("cfg", 0700); err != nil {
		t.Fatal(err)
	}
}

// A local Go fixture implements only the start handshake and an empty catalog.
// It neither links a model client nor reads inherited credentials.
func fixedPeer(t *testing.T) string {
	t.Helper()
	dir := t.TempDir()
	source := filepath.Join(dir, "peer.go")
	binary := filepath.Join(dir, "peer")
	const body = `package main
import("encoding/json";"os")
func main(){
 in,out:=json.NewDecoder(os.Stdin),json.NewEncoder(os.Stdout)
 for{
 var request map[string]any
 if in.Decode(&request)!=nil{return}
 if id:=request["id"];id!=nil{out.Encode(map[string]any{"id":id,"result":map[string]any{"data":[]any{}}})}
 }
}`
	if err := os.WriteFile(source, []byte(body), 0600); err != nil {
		t.Fatal(err)
	}
	cmd := exec.CommandContext(t.Context(), "go", "build", "-o", binary, source)
	cmd.Env = []string{"CGO_ENABLED=0", "GOTOOLCHAIN=local", "GOENV=off", "GOWORK=off", "GOPROXY=off", "GOFLAGS=-mod=readonly -buildvcs=false"}
	for _, key := range []string{"HOME", "PATH", "TMPDIR", "GOPATH", "GOCACHE", "GOMODCACHE"} {
		cmd.Env = append(cmd.Env, key+"="+os.Getenv(key))
	}
	if data, err := cmd.CombinedOutput(); err != nil {
		t.Fatal(err, string(data))
	}
	return binary
}

func TestServiceBootstrap(t *testing.T) {
	raw, err := os.ReadFile("../../../tests/fixtures/poolservice.json")
	if err != nil {
		t.Fatal(err)
	}
	var f struct {
		Cases []struct{ Input, Error string }
	}
	if err = json.Unmarshal(raw, &f); err != nil || len(f.Cases) == 0 {
		t.Fatal(err)
	}
	isolated(t)
	for _, tc := range f.Cases {
		if err := ServeUnix(t.Context(), "cfg", "absent", "snapshot", strings.NewReader(tc.Input), io.Discard); err == nil || err.Error() != tc.Error {
			t.Fatal(err)
		}
	}
	for _, bad := range []string{"invalid", `{"proxy":{"a":1},"denied_paths":[]}`, `{"proxy":{},"denied_paths":[false]}`} {
		if _, err := bootstrap("cfg", "missing", "s", strings.NewReader(bad+"\n"), io.Discard); err == nil {
			t.Fatal(bad)
		}
	}
	if err := os.Mkdir(filepath.Join("cfg", vocab.ApprovalPolicyFilename), 0700); err != nil {
		t.Fatal(err)
	}
	if _, err := bootstrap("cfg", "missing", "s", strings.NewReader(startup), io.Discard); err == nil {
		t.Fatal("non-file policy")
	}
}

func TestPrivatePoolService(t *testing.T) {
	binary := fixedPeer(t)
	isolated(t)
	if err := writeAddress(filepath.Join("cfg", protocol.State), "cfg/pool.sock", "old"); err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(t.Context())
	defer cancel()
	done := make(chan error, 1)
	var notices bytes.Buffer
	go func() { done <- ServeUnix(ctx, "cfg", binary, "snapshot", strings.NewReader(startup), &notices) }()
	deadline := time.Now().Add(defaults.AppRPCTimeout)
	var state message
	for {
		var err error
		state, err = protocol.ReadState("cfg")
		if err == nil && state["token"] != "old" {
			break
		}
		if time.Now().After(deadline) {
			t.Fatal("no pool state", err)
		}
		select {
		case err := <-done:
			t.Fatalf("startup: %v (%s)", err, notices.String())
		case <-time.After(defaults.PoolLockPoll):
		}
	}
	observer, err := stops.ReadPrivate(filepath.Join("cfg", observerFile))
	if err != nil || observer["token"] == state["token"] {
		t.Fatal(observer, err)
	}
	addr := state["socket_path"].(string)
	if info, err := os.Stat(addr); err != nil || info.Mode().Perm() != 0600 {
		t.Fatal(info, err)
	}
	call := func(token any, action string) message {
		conn, err := net.Dial("unix", addr)
		if err != nil {
			t.Fatal(err)
		}
		defer conn.Close()
		sendFrame(t, conn, message{"token": token, "action": action})
		return receiveFrame(t, transport.NewLineReader(conn))
	}
	if public := call(observer["token"], "status"); public["pid"] != nil || public["phase"] != open {
		t.Fatal(public)
	}
	if control := call(state["token"], "stop"); control["stopping"] != true || control["codex"] != binary {
		t.Fatal(control)
	}
	if err := <-done; err != nil {
		t.Fatal(err)
	}
	for _, name := range []string{protocol.State, observerFile, transport.SocketName} {
		if _, err := os.Lstat(filepath.Join("cfg", name)); !os.IsNotExist(err) {
			t.Fatal("file left behind", name)
		}
	}
}

func TestStartupAndPublicationFailures(t *testing.T) {
	isolated(t)
	var diagnostics bytes.Buffer
	s, err := bootstrap("cfg", "absent", "s", strings.NewReader(startup), &diagnostics)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.Mkdir(filepath.Join("cfg", observerFile), 0700); err != nil {
		t.Fatal(err)
	}
	s.observer("")
	s.observer("socket")
	if !strings.Contains(diagnostics.String(), "Cannot remove") || !strings.Contains(diagnostics.String(), "Cannot write") {
		t.Fatal(diagnostics.String())
	}
	if err := writeAddress("state", "\xff", "token"); err == nil {
		t.Fatal("invalid wire value")
	}
	s.config = "absent/sub/"
	if err = s.listen(t.Context()); err == nil {
		t.Fatal("missing socket directory")
	}
	s.config = "cfg"
	if err = os.WriteFile(filepath.Join(s.config, transport.SocketName), nil, 0600); err != nil {
		t.Fatal(err)
	}
	if err = s.listen(t.Context()); err == nil {
		t.Fatal("occupied socket path accepted")
	}
	if err = s.publish(t.Context(), nil, "missing"); err == nil {
		t.Fatal("missing socket")
	}
	if err = os.Mkdir(filepath.Join("cfg", protocol.State), 0700); err != nil {
		t.Fatal(err)
	}
	if err = ServeUnix(t.Context(), "cfg", "absent", "s", strings.NewReader(startup), io.Discard); err == nil {
		t.Fatal("state directory")
	}
	if err = os.WriteFile("socket", nil, 0600); err != nil {
		t.Fatal(err)
	}
	if err = s.publish(t.Context(), nil, "socket"); err == nil {
		t.Fatal("state publication failed")
	}
	if err = os.Remove(filepath.Join("cfg", protocol.State)); err != nil {
		t.Fatal(err)
	}
	if err = s.serve(t.Context()); err == nil {
		t.Fatal("missing peer")
	}
	s.codex = "cfg/inside"
	if err = s.serve(t.Context()); err == nil {
		t.Fatal("executable inside config")
	}
	if err = os.WriteFile("not-dir", nil, 0600); err != nil {
		t.Fatal(err)
	}
	s.config = "not-dir"
	if err = s.serve(t.Context()); err == nil {
		t.Fatal("file accepted as config")
	}
}

func TestMonitorStopAndRotation(t *testing.T) {
	isolated(t)
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	s, err := bootstrap("cfg", "absent", "s", strings.NewReader(startup), io.Discard)
	if err != nil {
		t.Fatal(err)
	}
	if err = s.monitor(ctx, nil); err != nil || !s.stopping {
		t.Fatal(err)
	}
	s.stopping = false
	fail := make(chan error, 1)
	fail <- io.ErrClosedPipe
	if err = s.monitor(t.Context(), fail); !errors.Is(err, io.ErrClosedPipe) {
		t.Fatal(err)
	}
	b, app := dispatchBroker(t)
	s.broker = b
	close(app.done)
	if err = s.monitor(t.Context(), nil); err != nil || !s.stopping {
		t.Fatal(err)
	}
}

func TestReplacementLaunchFailure(t *testing.T) {
	binary := fixedPeer(t)
	isolated(t)
	s, err := bootstrap("cfg", binary, "snapshot", strings.NewReader(startup), io.Discard)
	if err != nil {
		t.Fatal(err)
	}
	s.dir = t.TempDir()
	defer s.teardown()
	if err = s.start(t.Context()); err != nil {
		t.Fatal(err)
	}
	old := s.instance
	s.drain()
	s.codex = "missing"
	if err = s.monitor(t.Context(), nil); err == nil || !s.stopping || old == s.instance {
		t.Fatal("replacement failure not propagated", err)
	}
}
