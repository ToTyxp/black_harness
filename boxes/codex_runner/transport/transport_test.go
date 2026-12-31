package transport

import (
	"bbx-go/boxes/codex_runner/defaults"
	"bbx-go/boxes/codex_runner/protocol"
	"bufio"
	"encoding/json"
	"errors"
	"io"
	"math"
	"net"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
	"time"
)

type message = protocol.Message

func TestControlInterval(t *testing.T) {
	if got := ControlInterval(nil); got != defaults.ControlTimeout {
		t.Fatalf("uninterruptible control wait: %v", got)
	}
	called := false
	check := func() bool { called = true; return true }
	if got := ControlInterval(check); got != defaults.CancelPoll || called {
		t.Fatalf("interruptible control wait: %v, callback invoked: %t", got, called)
	}
}

func TestCodexTransportContract(t *testing.T) {
	data, err := os.ReadFile("../../../tests/fixtures/codextransport.json")
	if err != nil {
		t.Fatal(err)
	}
	var ref struct {
		Lock, Socket, Prefix, Root, Path string
		Launch                           string `json:"launch_lock"`
		Offline                          message
		Cases                            []struct {
			Line  string
			Reply message
		}
	}
	if err = json.Unmarshal(data, &ref); err != nil {
		t.Fatal(err)
	}
	path, err := NewSocketPath("cfg")
	if err != nil || path != ref.Path || Lock != ref.Lock || LaunchLock != ref.Launch || SocketName != ref.Socket || SocketPrefix != ref.Prefix || ShortSocketRoot != ref.Root {
		t.Fatal("transport naming differs")
	}
	offline := Control(UnixPoolTransport{}, t.TempDir(), "status", time.Second)
	if !reflect.DeepEqual(offline, ref.Offline) {
		t.Fatalf("offline: %v", offline)
	}
	client, server := net.Pipe()
	defer client.Close()
	defer server.Close()
	source := ""
	for _, c := range ref.Cases {
		source += c.Line
	}
	if source == "" {
		t.Fatal("empty frame samples")
	}
	go io.WriteString(server, source)
	reader := NewLineReader(client)
	for _, c := range ref.Cases {
		wait := time.Second
		msg, err := reader.Read(&wait, nil)
		got, _ := json.Marshal(msg)
		want, _ := json.Marshal(c.Reply)
		if err != nil || string(got) != string(want) {
			t.Fatalf("reply %v %v, want %v", msg, err, c.Reply)
		}
	}
}

func TestBufferedReadCancellation(t *testing.T) {
	a, b := net.Pipe()
	defer a.Close()
	defer b.Close()
	r := NewLineReader(a)
	go io.WriteString(b, `{"one":`)
	polls := 0
	check := func() bool {
		if len(r.buffer) > 0 {
			polls++
		}
		return polls >= 2
	}
	if _, err := r.Read(nil, check); !errors.Is(err, ErrTurnCancelled) {
		t.Fatalf("cancelled %v", err)
	}
	go io.WriteString(b, "1}\n{\"two\":2}\n")
	timeout := time.Second
	first, err := r.Read(&timeout, nil)
	if err != nil || first["one"] != 1 {
		t.Fatalf("partial %v %v", first, err)
	}
	zero := time.Duration(0)
	second, err := r.Read(&zero, nil)
	if err != nil || second["two"] != 2 {
		t.Fatalf("prefetched %v %v", second, err)
	}
	if _, err = r.Read(&zero, nil); !errors.Is(err, os.ErrDeadlineExceeded) {
		t.Fatalf("deadline: %v", err)
	}
	timeout = time.Millisecond
	if _, err = r.Read(&timeout, nil); !errors.Is(err, os.ErrDeadlineExceeded) {
		t.Fatalf("idle timeout: %v", err)
	}
	r.buffer = make([]byte, protocol.MessageLimit, protocol.MessageLimit+1)
	for _, line := range [][]byte{r.buffer, append(r.buffer, '\n')} {
		r.buffer = line
		if _, err := r.Read(nil, nil); err == nil || !strings.Contains(err.Error(), "size limit") {
			t.Fatalf("oversize: %v", err)
		}
	}
}

type failedReader struct {
	net.Conn
	err error
}

func (c failedReader) Read([]byte) (int, error) { return 0, c.err }

func TestLineErrors(t *testing.T) {
	a, b := net.Pipe()
	defer b.Close()
	if _, err := NewLineReader(failedReader{a, io.EOF}).Read(nil, nil); err == nil || !strings.Contains(err.Error(), "incomplete") {
		t.Fatalf("unexpected eof %v", err)
	}
	if _, err := NewLineReader(failedReader{a, io.ErrShortBuffer}).Read(nil, nil); !errors.Is(err, io.ErrShortBuffer) {
		t.Fatal(err)
	}
	a.Close()
	if _, err := NewLineReader(a).Read(nil, nil); err == nil {
		t.Fatal("accepted closed socket")
	}
}

type pipeTransport struct {
	UnixPoolTransport
	client net.Conn
}

func (p pipeTransport) Connect(string, message, time.Duration) (net.Conn, error) {
	return p.client, nil
}

func writeState(t *testing.T, dir, text string) {
	t.Helper()
	if err := os.WriteFile(filepath.Join(dir, protocol.State), []byte(text+"\n"), 0600); err != nil {
		t.Fatal(err)
	}
}

func TestExchange(t *testing.T) {
	dir := t.TempDir()
	tr := UnixPoolTransport{}
	if _, _, err := Exchange(tr, dir, nil, time.Second, func() bool { return true }, nil); !errors.Is(err, ErrTurnCancelled) {
		t.Fatal(err)
	}
	writeState(t, dir, "{}")
	if _, _, err := Exchange(tr, dir, nil, time.Second, nil, nil); err == nil {
		t.Fatal("invalid socket connected")
	}
	a, b := net.Pipe()
	defer b.Close()
	if _, _, err := Exchange(pipeTransport{tr, a}, dir, nil, time.Second, nil, nil); err == nil {
		t.Fatal("missing token")
	}
	if _, err := b.Read(make([]byte, 1)); err != io.EOF {
		t.Fatal("failed send retained connection")
	}
	if err := send(a, time.Now(), nil, nil, nil, nil); err == nil {
		t.Fatal("closed deadline")
	}
	if err := send(a, time.Now(), nil, nil, func() bool { return true }, nil); err != ErrTurnCancelled {
		t.Fatal(err)
	}
	a, b = net.Pipe()
	defer a.Close()
	defer b.Close()
	state := message{"token": "local"}
	if err := send(a, time.Now(), state, message{"x": math.NaN()}, nil, nil); err == nil {
		t.Fatal("invalid JSON")
	}
	if err := send(a, time.Now(), state, nil, nil, func() error { return io.ErrClosedPipe }); err != io.ErrClosedPipe {
		t.Fatal(err)
	}
	writeState(t, dir, `{"token":"local"}`)
	seen := make(chan string, 1)
	go func() {
		bytes, _ := bufio.NewReader(b).ReadBytes('\n')
		msg, _ := protocol.DecodeFrame(bytes)
		if msg["action"] == "status" && msg["token"] == "local" {
			seen <- "ok"
		} else {
			seen <- "bad"
		}
		io.WriteString(b, "{\"running\":true}\n")
	}()
	request := message{"token": "ignored", "action": "status"}
	callback := false
	conn, r, err := Exchange(pipeTransport{tr, a}, dir, request, time.Second, nil, func() error { callback = true; return nil })
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close()
	if !callback || request["token"] != "ignored" || <-seen != "ok" {
		t.Fatal("bad token or callback")
	}
	reply, err := r.Read(nil, nil)
	if err != nil || reply["running"] != true {
		t.Fatalf("bad reply %v: %v", reply, err)
	}
}

type trackedWrites struct {
	net.Conn
	deadlines []time.Time
}

func (c *trackedWrites) SetWriteDeadline(at time.Time) error {
	c.deadlines = append(c.deadlines, at)
	return c.Conn.SetWriteDeadline(at)
}

func TestExchangeReleasesInitialDeadline(t *testing.T) {
	dir := t.TempDir()
	writeState(t, dir, `{"token":"local"}`)
	a, b := net.Pipe()
	defer a.Close()
	defer b.Close()
	tracked := &trackedWrites{Conn: a}
	peer := make(chan string, 1)
	go func() {
		r := bufio.NewReader(b)
		r.ReadString('\n')
		line, _ := r.ReadString('\n')
		peer <- line
	}()
	conn, _, err := Exchange(pipeTransport{client: tracked}, dir, message{"action": "turn"}, time.Second, nil, nil)
	if err != nil {
		t.Fatal(err)
	}
	if len(tracked.deadlines) != 2 || tracked.deadlines[0].IsZero() || !tracked.deadlines[1].IsZero() {
		t.Fatalf("initial deadline leaked: %v", tracked.deadlines)
	}
	if _, err := io.WriteString(conn, "{\"approval_id\":3}\n"); err != nil || <-peer != "{\"approval_id\":3}\n" {
		t.Fatalf("callback failed: %v", err)
	}
	if err = send(a, time.Now().Add(time.Second), message{"token": "local"}, nil, nil, func() error { return b.Close() }); err == nil {
		t.Fatal("did not report interrupted write")
	}
}
