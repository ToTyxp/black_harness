package turn

import (
	"context"
	"errors"
	"maps"
	"os"
	"time"

	"bbx-go/boxes/codex_runner/appserver"
	"bbx-go/boxes/codex_runner/modeltiers"
	"bbx-go/boxes/codex_runner/settings"
	"bbx-go/contracts/policies/modelpolicy"
	"bbx-go/vocab"
)

func (t *Turn) Run(parent context.Context) Message {
	if sid := t.SessionID(); sid != "" && !t.app.Route(sid, t.route) {
		return t.Result(74, "session_busy", "")
	}
	t.mu.Lock()
	t.usage.Started = time.Now()
	t.lastLiveness = t.usage.Started
	t.mu.Unlock()
	ctx, cancel, err := t.runContext(parent)
	if err != nil {
		return t.failure(err)
	}
	defer cancel()
	defer clear(t.fileChanges)
	outcome, err := t.withTiers(ctx)
	if err == nil {
		return outcome
	}
	if errors.Is(err, context.Canceled) && errors.Is(context.Cause(ctx), context.DeadlineExceeded) {
		err = context.DeadlineExceeded
	}
	return t.failure(err)
}

func (t *Turn) failure(err error) Message {
	var budget BudgetRejected
	var mismatch settings.SandboxMismatch
	var rpc appserver.RPCError
	var denied *appserver.RPCRejected
	var oversized *appserver.RPCOversized
	var fs *os.PathError
	switch {
	case errors.As(err, &budget):
		return t.Result(64, "budget_rejected", err.Error())
	case errors.As(err, &mismatch):
		return t.Result(64, "sandbox_mismatch", err.Error())
	case errors.Is(err, context.DeadlineExceeded):
		return t.Result(vocab.TurnTimeoutExitCode, "turn_timeout", "")
	case errors.Is(err, context.Canceled):
		return t.Result(130, "turn_cancelled", "")
	case errors.As(err, &rpc) || errors.As(err, &denied) || errors.As(err, &oversized) || errors.As(err, &fs):
		return t.Result(vocab.TempFailureExitCode, "app_server_error", err.Error())
	default:
		return t.Result(vocab.TempFailureExitCode, "app_server_protocol_error", err.Error())
	}
}

func (t *Turn) withTiers(ctx context.Context) (Message, error) {
	candidates := t.options.TierCandidates
	open := false
	for {
		var tier *string
		if len(candidates) > 0 {
			tier = &candidates[0]
			candidates = candidates[1:]
		}
		var err error
		dropped := false
		if !open {
			t.mu.Lock()
			t.usage.RequestedTier = tier
			t.mu.Unlock()
			var reply Message
			reply, err = t.OpenThread(ctx, settings.ThreadParams(t.request, t.policy, tier))
			if err == nil {
				open = true
				dropped = modeltiers.WasServiceTierSilentlyDropped(reply, tier, candidates)
			}
		}
		if !dropped && err == nil {
			err = t.begin(ctx, tier)
			if err == nil {
				var result Message
				result, err = t.Events(ctx)
				if err == nil && !t.canRetry(result, tier, candidates) {
					return result, nil
				}
			}
		}
		if err != nil {
			var rejected *appserver.RPCRejected
			if !errors.As(err, &rejected) || len(t.route.Snapshot().Active) > 0 ||
				!modeltiers.ShouldFallbackServiceTier(err.Error(), tier, candidates) {
				return nil, err
			}
		}
		if err := t.retireTier(tier); err != nil {
			return nil, err
		}
	}
}

func (t *Turn) canRetry(result Message, tier *string, remaining []string) bool {
	return result["status"] != 0 && result["reason"] == "turn_failed" && len(t.usage.Steps) == 0 && t.output.final == "" &&
		modeltiers.ShouldFallbackServiceTier(text(result["detail"]), tier, remaining)
}

func (t *Turn) retireTier(tier *string) error {
	state := t.route.Snapshot()
	if len(state.Active) > 0 || len(state.Children) > 0 {
		return appserver.RPCError("Cannot retry with unsettled child activity")
	}
	_, _, _, _, ids := t.StartEvidence()
	if finish := t.options.FinishAttempt; finish != nil && len(ids) > 0 {
		if t.TurnID() == "" {
			if len(ids) != 1 {
				return errors.New("ambiguous turn start")
			}
			if err := t.RegisterStart(ids[0]); err != nil {
				return err
			}
		}
		if err := finish(t); err != nil {
			return err
		}
	}
	if mark := t.options.RecordUnsupportedTier; tier != nil && mark != nil {
		mark(t.options.ModelKey, *tier)
		if t.resolved != "" && t.resolved != t.options.ModelKey {
			mark(t.resolved, *tier)
		}
	}
	clear(t.fileChanges)
	t.mu.Lock()
	t.output.final = ""
	t.output.incomplete = false
	t.output.deltas = nil
	t.output.tail = nil
	clear(t.output.meta)
	t.usage.ResolvedTier = nil
	t.mu.Unlock()
	return nil
}

type fileStamp struct{ mtime, size int64 }

func fingerprint(cwd string) map[string]fileStamp {
	entries, err := os.ReadDir(cwd)
	if err != nil {
		return nil
	}
	return sample(entries)
}

func sample(entries []os.DirEntry) map[string]fileStamp {
	files := make(map[string]fileStamp)
	for _, entry := range entries {
		info, err := entry.Info()
		if err != nil {
			return nil
		}
		files[entry.Name()] = fileStamp{info.ModTime().UnixNano(), info.Size()}
	}
	return files
}

type boundaries struct {
	soft, hard     time.Time
	idle, overtime time.Duration
	baseline       map[string]fileStamp
}

func seconds(s float64) time.Duration { return time.Duration(s * float64(time.Second)) }

func (t *Turn) runContext(parent context.Context) (context.Context, context.CancelFunc, error) {
	if timeout := t.request["timeout_sec"]; timeout != nil {
		value, ok := timeout.(float64)
		if n, integer := timeout.(int); integer {
			value = float64(n)
			ok = true
		}
		if !ok {
			return nil, nil, errors.New("invalid timeout")
		}
		ctx, cancel := context.WithDeadline(parent, t.usage.Started.Add(seconds(value)))
		return ctx, cancel, nil
	}
	limits, err := modelpolicy.ResolveTurnTimeouts(t.policy.Role, optional(text(t.request["effort"])))
	if err != nil {
		return nil, nil, err
	}
	policy := modelpolicy.Default()
	b := boundaries{soft: t.usage.Started.Add(seconds(limits.SoftSec)), hard: t.usage.Started.Add(seconds(limits.MaxSec)),
		idle: seconds(policy.Timeouts["idle_sec"]), overtime: seconds(policy.Timeouts["overtime_idle_sec"])}
	if t.policy.Sandbox != "readonly" {
		b.baseline = fingerprint(t.policy.CWD)
	}
	ctx, stop := context.WithCancelCause(parent)
	done := make(chan struct{})
	go func() { defer close(done); b.watch(ctx, stop, t) }()
	return ctx, func() { stop(nil); <-done }, nil
}

func (b *boundaries) next(t *Turn, now time.Time) time.Time {
	t.mu.Lock()
	defer t.mu.Unlock()
	if !b.soft.IsZero() && !now.Before(b.soft) {
		b.soft = time.Time{}
		if !t.progress && b.baseline != nil {
			if current := fingerprint(t.policy.CWD); current != nil && !maps.Equal(current, b.baseline) {
				t.heartbeat(true)
			}
		}
		b.baseline = nil
		if !t.progress {
			return now
		}
		b.idle = b.overtime
	}
	deadline := t.lastLiveness.Add(b.idle)
	if b.hard.Before(deadline) {
		deadline = b.hard
	}
	if !b.soft.IsZero() && b.soft.Before(deadline) {
		deadline = b.soft
	}
	return deadline
}

func (b *boundaries) watch(ctx context.Context, stop context.CancelCauseFunc, t *Turn) {
	for {
		wait := time.Until(b.next(t, time.Now()))
		if wait <= 0 {
			stop(context.DeadlineExceeded)
			return
		}
		select {
		case <-ctx.Done():
			return
		case <-time.After(wait):
		}
	}
}
