// Package mcp serves the newline-delimited JSON-RPC bridge. A tool request
// occupies a slot through the final response write, including batch delivery.
package mcp

import (
	"context"
	"encoding/json"
	"io"
	"slices"
	"sync"
	"sync/atomic"
	"time"

	"bbx-go/assembly/egress"
	"bbx-go/contracts/cli/grammar"
	api "bbx-go/contracts/cli/mcp"
	"bbx-go/contracts/policies/modelpolicy"
)

type object = map[string]any

const batchProtocol = "2025-03-26"

func ProtocolVersions() []string {
	return []string{"2025-11-25", "2025-06-18", batchProtocol, "2024-11-05"}
}

// Config is the frozen launch context. Env contains only the settings that
// the host explicitly shares with the bridge and its CLI children.
type Config struct {
	Entry, Workspace, Protocol string
	Env                        map[string]string
	RecordRejection            func(code string) string
}

type bridge struct {
	config                   Config
	out, diagnostics         io.Writer
	timeout                  api.Timeouts
	limit                    int
	stopped                  atomic.Bool
	writes, diagnosticWrites sync.Mutex

	mu       sync.Mutex
	active   map[any]context.CancelFunc
	workers  int
	idle     chan struct{}
	versions map[string]string
}

func newBridge(config Config, out, diagnostics io.Writer) *bridge {
	if config.Protocol == "" {
		config.Protocol = ProtocolVersions()[0]
	}
	return &bridge{
		config: config, out: out, diagnostics: diagnostics, timeout: api.DefaultTimeouts(),
		limit:  modelpolicy.GetPoolPolicy().MaxActiveTurns,
		active: map[any]context.CancelFunc{}, versions: map[string]string{},
	}
}

func result(id, body any) object {
	return object{"jsonrpc": "2.0", "id": id, "result": body}
}

func rpcError(id any, code int, message string) object {
	return object{"jsonrpc": "2.0", "id": id, "error": object{"code": code, "message": message}}
}

func (b *bridge) send(response any) {
	if response == nil {
		return
	}
	b.writes.Lock()
	defer b.writes.Unlock()
	if !b.stopped.Load() && egress.EmitMCPFrame(b.out, response) != nil {
		b.stopped.Store(true)
	}
}

func validID(id any) bool {
	switch id.(type) {
	case nil, string, int, float64, json.Number:
		return true
	}
	return false
}

func (b *bridge) notification(method string, params object) {
	if id, ok := params["requestId"]; method == "notifications/cancelled" && ok && validID(id) {
		b.mu.Lock()
		if cancel := b.active[id]; cancel != nil {
			cancel()
		}
		b.mu.Unlock()
	}
}

func (b *bridge) start(id any, params object, respond func(any)) string {
	b.mu.Lock()
	defer b.mu.Unlock()
	if b.active[id] != nil {
		return "A BBX tool call is already active for this request ID"
	}
	if b.workers >= b.limit {
		return "Too many concurrent BBX tool calls"
	}
	if b.workers == 0 {
		b.idle = make(chan struct{})
	}
	ctx, cancel := context.WithTimeout(context.Background(), time.Duration(b.timeout.CallSec)*time.Second)
	b.active[id] = cancel
	b.workers++
	go func() {
		body := b.call(ctx, params)
		cancel()
		b.mu.Lock()
		delete(b.active, id)
		b.mu.Unlock()
		respond(result(id, body))
		b.mu.Lock()
		b.workers--
		if b.workers == 0 {
			close(b.idle)
		}
		b.mu.Unlock()
	}()
	return ""
}

func (b *bridge) finish() {
	b.mu.Lock()
	for _, cancel := range b.active {
		cancel()
	}
	idle := b.idle
	b.mu.Unlock()
	if idle != nil {
		select {
		case <-idle:
		case <-time.After(time.Duration(b.timeout.ShutdownGraceSec) * time.Second):
			b.stopped.Store(true)
		}
	}
}

func (b *bridge) request(raw any, respond func(any)) {
	msg, _ := raw.(object)
	method, ok := msg["method"].(string)
	id, present := msg["id"]
	if msg["jsonrpc"] != "2.0" || !ok || !validID(id) {
		respond(rpcError(nil, -32600, "Invalid Request"))
		return
	}
	rawParams, exists := msg["params"]
	params, valid := rawParams.(object)
	if !present {
		b.notification(method, params)
		respond(nil)
		return
	}
	if exists && !valid {
		respond(rpcError(id, -32602, "Expected an object for params"))
		return
	}
	switch method {
	case "initialize":
		version, _ := params["protocolVersion"].(string)
		if !slices.Contains(ProtocolVersions(), version) {
			version = ProtocolVersions()[0]
		}
		b.config.Protocol = version
		respond(result(id, object{
			"protocolVersion": version,
			"serverInfo":      object{"name": api.ServerKey, "version": grammar.ContractVersion},
			"capabilities":    object{"tools": object{}},
		}))
	case "ping":
		respond(result(id, object{}))
	case "tools/list":
		respond(result(id, object{"tools": api.ToolSchemas()}))
	case "tools/call":
		if reason := b.start(id, params, respond); reason != "" {
			respond(result(id, b.rejected("MCP_CALL_REJECTED", reason)))
		}
	default:
		respond(rpcError(id, -32601, "Method not found"))
	}
}

func (b *bridge) receive(message any) {
	batch, ok := message.([]any)
	if !ok {
		b.request(message, b.send)
		return
	}
	if len(batch) == 0 || b.config.Protocol != batchProtocol {
		b.send(rpcError(nil, -32600, "Invalid Request"))
		return
	}
	var lock sync.Mutex
	remaining := len(batch)
	responses := make([]any, remaining)
	for i, item := range batch {
		b.request(item, func(response any) {
			lock.Lock()
			responses[i] = response
			remaining--
			last := remaining == 0
			lock.Unlock()
			if last {
				results := slices.DeleteFunc(responses, func(v any) bool { return v == nil })
				if len(results) > 0 {
					b.send(results)
				}
			}
		})
	}
}
