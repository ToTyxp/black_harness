package appserver

import (
	"bufio"
	"context"
	"io"
	"maps"
	"slices"
	"sync"

	"bbx-go/boxes/codex_runner/protocol"
	"bbx-go/contracts/ports/guard"
)

type RPCError string

func (e RPCError) Error() string { return string(e) }

type RPCOversized struct{}

func (*RPCOversized) Error() string { return "Oversized app-server response" }

type RPCRejected struct {
	Payload any
	wire    any
}

func (e *RPCRejected) Error() string {
	if e.wire != nil {
		return ErrorDetail(e.wire)
	}
	return ErrorDetail(e.Payload)
}

type response struct {
	result Message
	err    error
}
type pending struct {
	sid   string
	reply chan response
}

type AppServer struct {
	process          *childProcess
	config, instance string
	mu               sync.Mutex
	nextID           int
	waiting          map[int]pending
	routes, roots    map[string]*TurnRoute
	done             chan struct{}
	writes           chan struct{}
	input            io.WriteCloser
	output           io.ReadCloser
}

func NewAppServer(config, instance string) *AppServer {
	return &AppServer{
		config: config, instance: instance, waiting: map[int]pending{}, writes: make(chan struct{}, 1),
		routes: map[string]*TurnRoute{}, roots: map[string]*TurnRoute{}, done: make(chan struct{}),
	}
}

func (a *AppServer) Replacement() *AppServer { return NewAppServer(a.config, a.instance) }
func (a *AppServer) Done() <-chan struct{}   { return a.done }

// Route binds a root session only when it has no other owner.
func (a *AppServer) Route(sid string, route *TurnRoute) bool {
	a.mu.Lock()
	defer a.mu.Unlock()
	if old := a.routes[sid]; old != nil {
		return old == route
	}
	a.routes[sid] = route
	return true
}

func (a *AppServer) ThreadIDs(route *TurnRoute) []string {
	a.mu.Lock()
	defer a.mu.Unlock()
	var ids []string
	for sid, owner := range a.routes {
		if owner == route {
			ids = append(ids, sid)
		}
	}
	slices.Sort(ids)
	return ids
}

// ForgetIfIdle closes the gap between a final detach observation and actually
// dropping the route. A new dispatch must stay visible for the next pass.
func (a *AppServer) ForgetIfIdle(route *TurnRoute, prior RouteSnapshot) bool {
	a.mu.Lock()
	defer a.mu.Unlock()
	route.mu.Lock()
	defer route.mu.Unlock()
	if route.changed != prior.Changed || len(route.active) > 0 || len(route.pending) > 0 {
		return false
	}
	drop := func(_ string, owner *TurnRoute) bool { return owner == route }
	maps.DeleteFunc(a.routes, drop)
	maps.DeleteFunc(a.roots, drop)
	return true
}

func (a *AppServer) attach(input io.WriteCloser, output io.ReadCloser) {
	a.input, a.output = input, output
	go a.read()
}

func (a *AppServer) read() {
	in := bufio.NewReader(a.output)
	for {
		msg, err := protocol.ReadFrame(in)
		if err != nil || a.Dispatch(msg) != nil {
			break
		}
	}
	a.mu.Lock()
	defer a.mu.Unlock()
	for id, w := range a.waiting {
		w.reply <- response{err: RPCError("Codex app-server closed its stream")}
		delete(a.waiting, id)
	}
	notified := map[*TurnRoute]bool{}
	for _, r := range a.routes {
		if !notified[r] {
			r.enqueue(nil)
			notified[r] = true
		}
	}
	close(a.done)
}

func (a *AppServer) Send(message Message) error {
	return a.send(context.Background(), message)
}

func (a *AppServer) send(ctx context.Context, message Message) error {
	if a.input == nil {
		return RPCError("Codex app-server is unavailable")
	}
	wire, err := protocol.Encode(message)
	if err != nil {
		return err
	}
	select {
	case <-ctx.Done():
		return ctx.Err()
	case a.writes <- struct{}{}:
	}
	// Once accepted, a frame must finish even if the caller stops waiting.
	// Otherwise the next request could be appended to a partial JSON line.
	done := make(chan error, 1)
	go func() {
		defer func() { <-a.writes }()
		_, err := a.input.Write(wire)
		if err != nil {
			a.output.Close()
			err = RPCError("Codex app-server input stream is closed")
		}
		done <- err
	}()
	select {
	case <-ctx.Done():
		return ctx.Err()
	case err := <-done:
		return err
	}
}

// Call accepts the caller's deadline. Its buffered response never blocks
// unrelated traffic if that caller has already stopped waiting.
func (a *AppServer) Call(ctx context.Context, method string, params Message) (Message, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	a.mu.Lock()
	select {
	case <-a.done:
		a.mu.Unlock()
		return nil, RPCError("Codex app-server is unavailable")
	default:
	}
	a.nextID++
	id := a.nextID
	w := pending{reply: make(chan response, 1)}
	if method == "turn/start" {
		w.sid, _ = params["threadId"].(string)
	}
	a.waiting[id] = w
	a.mu.Unlock()
	defer func() { a.mu.Lock(); delete(a.waiting, id); a.mu.Unlock() }()
	if err := a.send(ctx, Message{"id": id, "method": method, "params": params}); err != nil {
		return nil, err
	}
	select {
	case <-ctx.Done():
		return nil, ctx.Err()
	case reply := <-w.reply:
		return reply.result, reply.err
	}
}

func (a *AppServer) Respond(message, result Message) error {
	method, _ := message["method"].(string)
	reply := Message{"id": message["id"]}
	if guard.IsRPCApprovalMethod(method) {
		if result == nil {
			result = protocol.ApprovalPayload(method, Message{}, nil)
		}
		reply["result"] = result
	} else {
		reply["error"] = Message{"code": -32601, "message": "Unsupported app-server request"}
	}
	return a.Send(reply)
}

func (a *AppServer) receive(message Message) {
	id, valid := message["id"].(int)
	a.mu.Lock()
	defer a.mu.Unlock()
	w, found := a.waiting[id]
	if !valid || !found {
		return
	}
	delete(a.waiting, id)
	w.reply <- a.resolve(message, w.sid)
}

func (a *AppServer) resolve(message Message, sid string) response {
	value, has := message["result"]
	if rejection, ok := message["error"]; ok {
		if has || rejection == nil {
			return response{err: RPCError("Ambiguous RPC response")}
		}
		return response{err: &RPCRejected{Payload: protocol.ErrorPayload(rejection), wire: rejection}}
	}
	result, _ := value.(Message)
	if r := a.routes[sid]; sid != "" && r != nil && result != nil {
		a.started(r, sid, protocol.TurnID(result))
	}
	if present(message["_oversized"]) {
		return response{err: &RPCOversized{}}
	}
	if result == nil {
		return response{err: RPCError("Invalid RPC result")}
	}
	return response{result: result}
}
