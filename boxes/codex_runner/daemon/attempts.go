package daemon

import (
	"context"
	"errors"
	"fmt"
	"time"

	"bbx-go/boxes/codex_runner/modeltiers"
	"bbx-go/boxes/codex_runner/stops"
	"bbx-go/boxes/codex_runner/turn"
	"bbx-go/contracts/ports/runner"
)

type broker struct {
	*pool
	model, effort *string
}

func optionalText(value any) *string {
	text, ok := value.(string)
	if !ok {
		return nil
	}
	return &text
}

func (b *broker) effectiveModel(request message, fallback *string) *string {
	if model := optionalText(request["model"]); model != nil && *model != "" {
		return model
	}
	if b.model != nil && *b.model != "" {
		return b.model
	}
	return fallback
}

// A provisional receipt precedes the RPC. Replacing just its turn ID after
// the reply keeps the exact lease and pool of the original attempt.
func (b *broker) persistStart(t *turn.Turn, tid string) error {
	req, _ := t.Request()["request_id"].(string)
	binding := t.Binding()
	attempt := t.AttemptID()
	if req == "" || attempt == "" || binding.LeaseID == "" {
		return nil
	}
	prepared := t.Prepared()
	if tid == "" {
		if prepared != nil {
			return nil
		}
		tid = fmt.Sprintf("pending-%d", time.Now().UnixNano())
	} else {
		if prepared == nil {
			return errors.New("Missing provisional start")
		}
		binding = *prepared
	}
	binding.TurnID = &tid
	if err := stops.RecordStart(b.config, req, attempt, binding, b.child.PID()); err != nil {
		b.Lock()
		b.drain()
		b.Unlock()
		return err
	}
	t.SetPrepared(&binding)
	return nil
}

func (b *broker) finishAttempt(t *turn.Turn) error {
	b.Lock()
	defer b.Unlock()
	if err := b.recordStop(t); err != nil {
		return err
	}
	t.SetPrepared(nil)
	binding := t.Binding()
	if binding.LeaseID != "" {
		for _, x := range b.turns {
			if x.turn == t {
				b.bindings[leaseKey{binding.LeaseID, binding.Generation}] = x.active
				break
			}
		}
	}
	return nil
}

func retryID(budget *runner.BudgetEnvelope, count int) (string, error) {
	if budget == nil {
		return "", errors.New("Missing attempt budget")
	}
	return runner.NextAttemptID(budget.AttemptID, count)
}
func (b *broker) reserve(ctx context.Context, c *turnConnection, t *turn.Turn, previous string) (*string, error) {
	req, _ := t.Request()["request_id"].(string)
	binding := t.Binding()
	if req == "" || binding.LeaseID == "" {
		return c.reserveAttempt(ctx, previous)
	}
	expected, err := retryID(t.Budget(), len(t.StartedAttemptIDs()))
	if err != nil {
		return nil, err
	}
	id := runner.AttemptIdentity{RequestID: req, AttemptID: expected, LeaseID: binding.LeaseID, Generation: binding.Generation}
	if exists, err := stops.HasRecord(b.config, id); err != nil || exists {
		return nil, err
	}
	t.ResetAttempt(expected)
	if err = b.persistStart(t, ""); err != nil {
		return nil, err
	}
	grant, err := c.reserveAttempt(ctx, previous)
	if grant == nil || *grant != expected {
		return nil, err
	}
	return grant, nil
}

func (b *broker) turnOptions(request message, c *turnConnection) turn.TurnOptions {
	tiers, catalogDefault := b.catalog.Snapshot()
	model := b.effectiveModel(request, catalogDefault)
	candidates := modeltiers.ResolveServiceTierCandidates(optionalText(request["service_tier"]), model, tiers, b.catalog.ActiveUnsupportedTiers(), nil)
	key := ""
	if model != nil {
		key = *model
	}
	return turn.TurnOptions{Approve: c.approve, DefaultEffort: b.effort, PoolInstanceID: b.instance, TierCandidates: candidates,
		PersistStart: b.persistStart, FinishAttempt: b.finishAttempt, ConfirmStart: c.confirmStart, ModelKey: key, RecordUnsupportedTier: b.catalog.RecordUnsupportedTier}
}
