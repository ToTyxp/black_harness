package turn

import (
	"context"
	"errors"
	"os"
	"path/filepath"
	"testing"
	"time"

	"bbx-go/boxes/codex_runner/appserver"
	"bbx-go/boxes/codex_runner/settings"
)

func TestFixedRun(t *testing.T) {
	c := frozen(t, "runnerrun")
	a := app()
	req := request(t)
	req["instructions"], req["output_schema"] = nil, nil
	a.call = func(ctx context.Context, method string, p Message) (Message, error) {
		switch method {
		case "thread/resume":
			return c["opening"].(Message), nil
		case "turn/start":
			if p["threadId"] != "s" {
				t.Error("lost session")
			}
			if err := a.Dispatch(c["event"].(Message)); err != nil {
				return nil, err
			}
			return Message{"turnId": "t"}, nil
		default:
			return nil, errors.New("unexpected method")
		}
	}
	tr, err := New(a, req, TurnOptions{})
	must(t, err)
	ctx, cancel := context.WithTimeout(t.Context(), 3*time.Second)
	defer cancel()
	outcome := tr.Run(ctx)
	for k, want := range c["outcome"].(Message) {
		if outcome[k] != want {
			t.Fatalf("%s expected %v: %+v", k, want, outcome)
		}
	}
	busy, err := New(a, req, TurnOptions{})
	must(t, err)
	if got := busy.Run(ctx); got["reason"] != "session_busy" {
		t.Fatal(got)
	}
}

func TestTurnFailures(t *testing.T) {
	tr := trial(t)
	for err, reason := range map[error]string{
		BudgetRejected("budget"):           "budget_rejected",
		settings.SandboxMismatch("policy"): "sandbox_mismatch",
		context.DeadlineExceeded:           "turn_timeout", context.Canceled: "turn_cancelled",
		appserver.RPCError("closed"): "app_server_error", errors.New("bad"): "app_server_protocol_error",
	} {
		if got := tr.failure(err); got["reason"] != reason {
			t.Fatalf("%v: %v", err, got)
		}
	}
	for _, value := range []any{0, 0.01} {
		a := app()
		a.call = func(ctx context.Context, _ string, _ Message) (Message, error) { <-ctx.Done(); return nil, ctx.Err() }
		req := request(t)
		req["timeout_sec"] = value
		tr, err := New(a, req, TurnOptions{})
		must(t, err)
		if got := tr.Run(t.Context()); got["reason"] != "turn_timeout" {
			t.Fatal(got)
		}
	}
	a := app()
	a.call = fixed(nil, &appserver.RPCRejected{Payload: "invalid"})
	tr, err := New(a, request(t), TurnOptions{})
	must(t, err)
	ctx, cancel := context.WithCancelCause(t.Context())
	cancel(context.DeadlineExceeded)
	a.call = fixed(nil, context.Canceled)
	if got := tr.Run(ctx); got["reason"] != "turn_timeout" {
		t.Fatal(got)
	}
	req := request(t)
	req["timeout_sec"] = "bad"
	a = app()
	tr, err = New(a, req, TurnOptions{})
	must(t, err)
	if got := tr.Run(t.Context()); got["reason"] != "app_server_protocol_error" {
		t.Fatal(got)
	}
	req = request(t)
	req["effort"] = "bad"
	tr, err = New(a, req, TurnOptions{})
	must(t, err)
	if _, _, err := tr.runContext(t.Context()); err == nil {
		t.Fatal("invalid effort")
	}
}

func TestTierRetirement(t *testing.T) {
	tier := "ultrafast"
	remaining := []string{"fast"}
	tr := trial(t)
	if !tr.canRetry(Message{"status": 1, "reason": "turn_failed", "detail": "unsupported service tier ultrafast"}, &tier, remaining) {
		t.Error("unsettled tier retry not identified")
	}
	tr.route.Started("s", "one")
	if err := tr.retireTier(&tier); err == nil {
		t.Fatal("active child ignored")
	}
	tr.route.Finished("s", "one")
	var finished bool
	tr.options.FinishAttempt = func(t *Turn) error { finished = t.TurnID() == "one"; return nil }
	tr.options.ModelKey = "policy"
	tr.resolved = "server"
	var records []string
	tr.options.RecordUnsupportedTier = func(k, v string) { records = append(records, k+":"+v) }
	must(t, tr.retireTier(&tier))
	if !finished || len(records) != 2 {
		t.Fatal("incomplete retirement", records)
	}
	tr.options.FinishAttempt = func(*Turn) error { return context.Canceled }
	if err := tr.retireTier(&tier); !errors.Is(err, context.Canceled) {
		t.Fatal(err)
	}
	tr.tid = ""
	tr.options.PersistStart = func(*Turn, string) error { return context.Canceled }
	if err := tr.retireTier(&tier); !errors.Is(err, context.Canceled) {
		t.Fatal(err)
	}
	tr.route.Finished("s", "two")
	if err := tr.retireTier(&tier); err == nil {
		t.Fatal("ambiguous start")
	}
}

func TestRetryAfterRejection(t *testing.T) {
	a := app()
	tr, err := New(a, request(t), TurnOptions{TierCandidates: []string{"ultrafast", "fast"}})
	must(t, err)
	var calls int
	a.call = func(context.Context, string, Message) (Message, error) {
		calls++
		if calls == 1 {
			return nil, &appserver.RPCRejected{Payload: "unsupported service tier ultrafast"}
		}
		return nil, context.Canceled
	}
	if got := tr.Run(t.Context()); calls != 2 || got["reason"] != "turn_cancelled" {
		t.Fatal(calls, got)
	}
	tr.route.Finished("s", "one")
	tr.options.FinishAttempt = func(*Turn) error { return context.Canceled }
	a.call = fixed(nil, &appserver.RPCRejected{Payload: "unsupported service tier ultrafast"})
	if got := tr.Run(t.Context()); got["reason"] != "turn_cancelled" {
		t.Fatal(got)
	}
}

type disappeared struct{ os.DirEntry }

func (disappeared) Info() (os.FileInfo, error) { return nil, os.ErrNotExist }
func TestSoftBoundary(t *testing.T) {
	tr := trial(t)
	dir := t.TempDir()
	tr.policy.CWD = dir
	tr.policy.Sandbox = "workspace-write"
	ctx, stop, err := tr.runContext(t.Context())
	must(t, err)
	stop()
	if ctx.Err() == nil {
		t.Fatal("clock leaked")
	}
	now := time.Now()
	b := boundaries{soft: now, hard: now.Add(time.Minute), idle: time.Second, overtime: 2 * time.Second, baseline: fingerprint(dir)}
	if b.next(tr, now) != now {
		t.Fatal("no progress granted additional time")
	}
	b.soft = now
	b.baseline = fingerprint(dir)
	must(t, os.WriteFile(filepath.Join(dir, "changed"), []byte("work"), 0600))
	if !b.next(tr, now).After(now) || !tr.progress || b.idle != b.overtime {
		t.Fatal("changed files did not count as progress")
	}
	if fingerprint(filepath.Join(dir, "missing")) != nil || sample([]os.DirEntry{disappeared{}}) != nil {
		t.Fatal("incomplete sample treated as progress")
	}
	b.hard = now
	if b.next(tr, now) != now {
		t.Fatal("hard deadline exceeded")
	}
	b.hard = now.Add(time.Minute)
	b.soft = now.Add(time.Millisecond)
	if b.next(tr, now) != b.soft {
		t.Fatal("missing soft wake")
	}
	b.hard = time.Now().Add(50 * time.Millisecond)
	expired, cancel := context.WithCancelCause(t.Context())
	b.watch(expired, cancel, tr)
	if !errors.Is(context.Cause(expired), context.DeadlineExceeded) {
		t.Fatal("deadline missed")
	}
}
