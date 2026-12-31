package turn

import (
	"context"
	"errors"
	"maps"
	"math"
	"slices"
	"strings"
	"time"

	"bbx-go/boxes/codex_runner/appserver"
	"bbx-go/boxes/codex_runner/defaults"
	"bbx-go/boxes/codex_runner/detach"
	"bbx-go/boxes/codex_runner/modeltiers"
	"bbx-go/boxes/codex_runner/protocol"
	"bbx-go/boxes/codex_runner/settings"
	"bbx-go/contracts/policies/modelpolicy"
	"bbx-go/contracts/ports/runner"
	"bbx-go/vocab"
)

type BudgetRejected string

func (e BudgetRejected) Error() string { return string(e) }

type startCall struct {
	done   chan struct{}
	cancel context.CancelFunc
	reply  Message
	err    error
}

func observed(r *appserver.TurnRoute) map[appserver.TurnKey]bool {
	state := r.Snapshot()
	maps.Copy(state.Active, state.Completed)
	return state.Active
}

func (t *Turn) ResetAttempt(id string) {
	t.mu.Lock()
	defer t.mu.Unlock()
	t.attemptID = id
	t.previous = observed(t.route)
	t.tid = ""
	t.start = nil
}

func (t *Turn) HasStartCall() bool { t.mu.Lock(); defer t.mu.Unlock(); return t.start != nil }
func (t *Turn) CancelStart() {
	t.mu.Lock()
	defer t.mu.Unlock()
	if t.start != nil {
		t.start.cancel()
	}
}

// A late start reply or its routed events can identify a turn to interrupt
// even when the caller's timeout expired before the reply arrived.
func (t *Turn) StartEvidence() (needed, replied, rejected bool, tid string, ids []string) {
	t.mu.Lock()
	defer t.mu.Unlock()
	for key := range observed(t.route) {
		if key.ThreadID == t.sid && !t.previous[key] {
			ids = append(ids, key.TurnID)
		}
	}
	if t.start == nil || t.tid != "" || slices.Contains(t.started, t.attemptID) {
		return false, false, false, "", ids
	}
	select {
	case <-t.start.done:
		var denied *appserver.RPCRejected
		id := protocol.TurnID(t.start.reply)
		return true, true, errors.As(t.start.err, &denied), text(scalar(id)), ids
	default:
		return true, false, false, "", ids
	}
}

func (t *Turn) RegisterStart(tid string) error {
	t.mu.Lock()
	if t.budget != nil {
		t.started = append(t.started, t.attemptID)
	}
	t.startUnknown = false
	t.mu.Unlock()
	if persist := t.options.PersistStart; persist != nil {
		if err := persist(t, tid); err != nil {
			return err
		}
	}
	t.mu.Lock()
	t.tid = tid
	t.mu.Unlock()
	return nil
}

func (t *Turn) Detach(ctx context.Context) error {
	return detach.Run(ctx, t.app, t.route, t)
}

func (t *Turn) checkEffort(effort string) error {
	levels := modelpolicy.Default().Roles["worker"].AllowedEfforts
	specified, limit := slices.Index(levels, effort), slices.Index(levels, t.budget.MaxEffort)
	if specified < 0 || specified > limit {
		return BudgetRejected("Reasoning effort outside frozen budget")
	}
	return nil
}

func (t *Turn) checkBudget(params Message) error {
	b := t.budget
	if b == nil {
		return nil
	}
	if b.MaxParallel < 1 || b.MaxAttempts.Compare(vocab.Integer{}) <= 0 {
		return BudgetRejected("Invalid budget limits")
	}
	if strings.TrimSpace(t.AttemptID()) == "" {
		return BudgetRejected("Missing attempt reservation")
	}
	if b.MaxAttempts.Compare(vocab.IntegerOf(len(t.StartedAttemptIDs()))) <= 0 {
		return BudgetRejected("Attempt limit reached")
	}
	if d := b.DeadlineTS; d != nil && !(*d > float64(time.Now().UnixNano())/1e9 && *d <= math.MaxFloat64) {
		return BudgetRejected("Invalid or expired budget deadline")
	}
	if frozen := b.FrozenModel; frozen != nil {
		requested := text(t.request["model"])
		if requested == "" {
			requested = t.options.ModelKey
		}
		if requested == "" {
			requested = t.resolved
		}
		if strings.TrimSpace(*frozen) == "" || requested != *frozen || t.resolved != *frozen {
			return BudgetRejected("Requested or resolved model differs from frozen model")
		}
		params["model"] = *frozen
	}
	effort := text(params["effort"])
	if effort == "" {
		effort = text(scalar(t.usage.Effort))
	}
	if err := t.checkEffort(effort); err != nil {
		return err
	}
	params["effort"] = effort
	return nil
}

func (t *Turn) checkSettings(values Message, opening bool) error {
	if err := settings.CheckSecurity(values, t.policy, opening); err != nil {
		return err
	}
	if t.budget == nil {
		return nil
	}
	expected := text(scalar(t.budget.FrozenModel))
	if expected == "" {
		expected = text(t.request["model"])
	}
	if expected == "" {
		expected = t.resolved
	}
	if value, ok := values["model"]; ok && expected != "" && strings.TrimSpace(text(value)) != expected {
		return BudgetRejected("Server model drift")
	}
	for _, name := range []string{"reasoningEffort", "effort"} {
		if value := values[name]; value != nil {
			if err := t.checkEffort(text(value)); err != nil {
				return err
			}
		}
	}
	return nil
}

func (t *Turn) applySettings(values Message, opening bool) error {
	if err := t.checkSettings(values, opening); err != nil {
		return err
	}
	t.mu.Lock()
	defer t.mu.Unlock()
	if model := strings.TrimSpace(text(values["model"])); model != "" {
		t.resolved = model
		t.usage.Model = &model
	}
	if tier := modeltiers.NormalizeServiceTier(values["serviceTier"]); tier != nil {
		t.usage.ResolvedTier = tier
	}
	return nil
}

func (t *Turn) OpenThread(ctx context.Context, params Message) (Message, error) {
	method := "thread/start"
	sid := t.SessionID()
	if sid != "" {
		method = "thread/resume"
		params["threadId"] = sid
		params["excludeTurns"] = true
	}
	wait, cancel := context.WithTimeout(ctx, defaults.AppRPCTimeout)
	defer cancel()
	reply, err := t.app.Call(wait, method, params)
	if err != nil {
		return nil, err
	}
	thread, _ := reply["thread"].(Message)
	actual := text(thread["id"])
	if actual == "" || sid != "" && actual != sid {
		return nil, appserver.RPCError("Codex returned an unexpected session ID")
	}
	if !t.app.Route(actual, t.route) {
		return nil, appserver.RPCError("Codex returned a session that is already running")
	}
	t.mu.Lock()
	t.sid = actual
	t.mu.Unlock()
	_, inner := thread["cwd"]
	if _, outer := reply["cwd"]; !inner && !outer {
		return nil, settings.SandboxMismatch("Codex did not confirm the working directory")
	}
	if err := t.applySettings(reply, true); err != nil {
		return nil, err
	}
	return reply, t.checkSettings(thread, false)
}

func (t *Turn) reserve(ctx context.Context, params Message) error {
	if err := t.checkBudget(params); err != nil {
		return err
	}
	previous := t.AttemptID()
	if t.budget == nil || !slices.Contains(t.StartedAttemptIDs(), previous) {
		return nil
	}
	if t.options.ReserveAttempt == nil {
		return BudgetRejected("No attempt allocator")
	}
	next, err := t.options.ReserveAttempt(ctx, previous)
	if err != nil {
		return err
	}
	if next == nil || *next == "" {
		return BudgetRejected("No attempt reservation")
	}
	if slices.Contains(t.StartedAttemptIDs(), *next) {
		return BudgetRejected("Attempt reservation reused")
	}
	t.ResetAttempt(*next)
	return t.checkBudget(params)
}

func (t *Turn) startParams(tier *string) Message {
	params := Message{"threadId": t.SessionID(), "input": []any{Message{"type": "text", "text": t.request["prompt"]}}}
	if effort := text(t.request["effort"]); effort != "" {
		params["effort"] = effort
	}
	if tier != nil && *tier != "" {
		params["serviceTier"] = *tier
	}
	if schema := t.request["output_schema"]; schema != nil {
		params["outputSchema"] = schema
	}
	return params
}

func (t *Turn) begin(ctx context.Context, tier *string) error {
	params := t.startParams(tier)
	if err := t.reserve(ctx, params); err != nil {
		return err
	}
	if err := ctx.Err(); err != nil {
		return err
	}
	t.ResetAttempt(t.AttemptID())
	if persist := t.options.PersistStart; persist != nil {
		if err := persist(t, ""); err != nil {
			return err
		}
	}
	// Only detach can abandon a dispatched start. The ordinary timeout
	// stops waiting but does not discard the server's late evidence.
	callCtx, cancel := context.WithCancel(context.WithoutCancel(ctx))
	call := &startCall{done: make(chan struct{}), cancel: cancel}
	t.mu.Lock()
	t.usage.RequestedTier = tier
	t.usage.StartAttempt()
	t.start = call
	t.startUnknown = t.budget != nil
	t.mu.Unlock()
	go func() {
		defer close(call.done)
		defer cancel()
		call.reply, call.err = t.app.Call(callCtx, "turn/start", params)
	}()
	wait, stop := context.WithTimeout(ctx, defaults.AppRPCTimeout)
	defer stop()
	select {
	case <-wait.Done():
		t.SetStartUnknown(true)
		return wait.Err()
	case <-call.done:
		var denied *appserver.RPCRejected
		if errors.As(call.err, &denied) {
			t.SetStartUnknown(false)
		}
		if call.err != nil {
			return call.err
		}
	}
	tid := protocol.TurnID(call.reply)
	if tid == nil {
		return appserver.RPCError("Codex app-server returned an invalid turn ID")
	}
	if err := t.RegisterStart(*tid); err != nil {
		return err
	}
	if t.budget != nil && t.options.ConfirmStart != nil {
		var binding *runner.PoolBinding
		if b := t.Binding(); b.LeaseID != "" {
			binding = &b
		}
		if err := t.options.ConfirmStart(ctx, t.AttemptID(), binding); err != nil {
			return err
		}
	}
	if err := t.checkSettings(call.reply, false); err != nil {
		return err
	}
	inner, _ := call.reply["turn"].(Message)
	return t.checkSettings(inner, false)
}
