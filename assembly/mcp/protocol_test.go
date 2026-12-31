package mcp

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"syscall"
	"testing"
	"time"

	"bbx-go/contracts/cli/receipt"
)

func TestBridgeContract(t *testing.T) {
	raw, err := os.ReadFile("../../tests/fixtures/mcpbridge.json")
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Cases []struct{ Input, Output json.RawMessage }
	}
	if err := json.Unmarshal(raw, &fixture); err != nil {
		t.Fatal(err)
	}
	var out bytes.Buffer
	b := newBridge(Config{}, &out, io.Discard)
	for _, c := range fixture.Cases {
		out.Reset()
		b.line(c.Input)
		var got, want any
		if err := json.Unmarshal(c.Output, &want); err != nil {
			t.Fatal(err)
		}
		if err := json.Unmarshal(out.Bytes(), &got); err != nil || !reflect.DeepEqual(got, want) {
			t.Fatalf("message %s got %s (%v), want %s", c.Input, &out, err, c.Output)
		}
	}
	b.line([]byte(`{"jsonrpc":"2.0","method":"tools/list","id":"tools"}`))
	if !strings.Contains(out.String(), "bbx_submit") || !strings.Contains(out.String(), "bbx_reverify") {
		t.Fatal("missing core or recovery tools")
	}
}

const ping = `{"jsonrpc":"2.0","id":1,"method":"ping"}`

func TestFrameDrain(t *testing.T) {
	var out bytes.Buffer
	var codes []string
	b := newBridge(Config{RecordRejection: func(code string) string { codes = append(codes, code); return "event" }}, &out, io.Discard)
	var f frame
	f.consume(b, []byte(ping+strings.Repeat(" ", receipt.MCPOutputLimitBytes-len(ping))+"\n"))
	f.consume(b, bytes.Repeat([]byte{'x'}, receipt.MCPOutputLimitBytes+1))
	f.consume(b, []byte(ping+"\n\xff\n"+`{"id":1,"id":2}`+"\n"+ping+"\n"))
	if !reflect.DeepEqual(codes, []string{"MCP_FRAME_TOO_LARGE", "INVALID_UTF8", "DUPLICATE_KEY"}) || f.draining || len(f.pending) != 0 ||
		strings.Count(out.String(), "preflight_event_id") != 3 || strings.Count(out.String(), `"result"`) != 2 {
		t.Fatalf("frame errors %v: %s", codes, &out)
	}
	out.Reset()
	b.config.RecordRejection = nil
	b.line([]byte("{"))
	if !strings.Contains(out.String(), "-32700") || strings.Contains(out.String(), "preflight_event_id") {
		t.Fatal(&out)
	}
}

type broken struct{}

func (broken) Write([]byte) (int, error) { return 0, io.ErrClosedPipe }
func (broken) Flush() error              { return io.ErrClosedPipe }

func inputFile(t *testing.T, text string) *os.File {
	t.Helper()
	path := filepath.Join(t.TempDir(), "frames")
	if err := os.WriteFile(path, []byte(text), 0600); err != nil {
		t.Fatal(err)
	}
	file, err := os.Open(path)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { file.Close() })
	return file
}

func TestReadLoop(t *testing.T) {
	var out bytes.Buffer
	in := inputFile(t, ping+"\n"+ping)
	if err := Serve(Config{}, in, &out, io.Discard); err != nil || strings.Count(out.String(), `"result"`) != 2 {
		t.Fatalf("pending EOF: %v %s", err, &out)
	}
	in.Close()
	if err := Serve(Config{}, in, io.Discard, io.Discard); !errors.Is(err, syscall.EBADF) {
		t.Fatal(err)
	}
	dir, err := os.Open(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	defer dir.Close()
	if err := Serve(Config{}, dir, io.Discard, io.Discard); err == nil {
		t.Fatal("directory was readable")
	}
	b := newBridge(Config{}, broken{}, io.Discard)
	if err := b.serve(inputFile(t, ping+"\n"+ping+"\n")); err != nil || !b.stopped.Load() {
		t.Fatalf("broken pipe: %v", err)
	}
	pipe, writer, err := os.Pipe()
	if err != nil {
		t.Fatal(err)
	}
	defer pipe.Close()
	go func() { time.Sleep(30 * time.Millisecond); writer.Close() }()
	b = newBridge(Config{}, io.Discard, io.Discard)
	b.timeout.IOPollSec = 0.001
	if err := b.serve(pipe); err != nil {
		t.Fatal(err)
	}
}

func TestNotificationsAndTypedIDs(t *testing.T) {
	var out bytes.Buffer
	b := newBridge(Config{Protocol: batchProtocol}, &out, io.Discard)
	b.line([]byte(`[{"jsonrpc":"2.0","method":"notifications/initialized"}]`))
	if out.Len() != 0 {
		t.Fatal("notification emitted a response")
	}
	for _, id := range []any{1, 1.0, "1"} {
		b.active[id] = func() {}
	}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	b.active[1.0] = cancel
	b.line([]byte(`{"jsonrpc":"2.0","method":"notifications/cancelled","params":{"requestId":1}}`))
	if ctx.Err() != nil {
		t.Fatal("integer cancelled floating ID")
	}
	b.line([]byte(`{"jsonrpc":"2.0","method":"notifications/cancelled","params":{"requestId":1.0}}`))
	if ctx.Err() == nil || out.Len() != 0 {
		t.Fatalf("cancelled: %v, out: %s", ctx.Err(), &out)
	}
	b.line([]byte(`{"jsonrpc":"2.0","id":"1","method":"tools/call"}`))
	if !strings.Contains(out.String(), "already active") {
		t.Fatal(&out)
	}
	b.limit = 0
	b.line([]byte(`{"jsonrpc":"2.0","id":2,"method":"tools/call"}`))
	if !strings.Contains(out.String(), "Too many concurrent") {
		t.Fatal(&out)
	}
	b.finish()
}

func TestConcurrentReplies(t *testing.T) {
	var out bytes.Buffer
	b := newBridge(Config{Protocol: batchProtocol}, &out, io.Discard)
	b.limit = 2
	b.line([]byte(`[{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"badA"}},{"jsonrpc":"2.0","id":"2","method":"tools/call","params":{"name":"badB"}}]`))
	b.finish()
	if b.workers != 0 || len(b.active) != 0 || !strings.Contains(out.String(), "badA") || strings.Index(out.String(), "badA") >= strings.Index(out.String(), "badB") {
		t.Fatal(&out)
	}
	b.timeout.ShutdownGraceSec = 0
	b.idle = make(chan struct{})
	b.finish()
	if !b.stopped.Load() {
		t.Fatal("shutdown grace did not stop writes")
	}
}
