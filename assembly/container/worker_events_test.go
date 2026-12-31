package container_test

import (
	"errors"
	"maps"
	"reflect"
	"testing"
	"time"

	"bbx-go/assembly/container"
	"bbx-go/contracts/ports/ledger"
	"bbx-go/contracts/ports/runner"
)

func TestWorkerEventsContract(t *testing.T) {
	type sample struct {
		Repo, Branch string
		Turn         runner.TurnResult
		AttemptID    *string `json:"attempt_id"`
		Event        ledger.FactEventInput
	}
	for _, tc := range workerCases[sample](t, "worker_events") {
		log := &workerEventLog{}
		before := maps.Clone(tc.Turn.Metrics)
		started := time.Now().Add(-500 * time.Millisecond)
		id := container.RecordCodexTurnEvent(log, tc.Repo, tc.Turn, started, tc.AttemptID, tc.Branch)
		if id != "recorded" || len(log.rows) != 1 {
			t.Fatalf("missing event for %q", tc.Turn.Reason)
		}
		got := log.rows[0]
		if got.DurationMS < 500 || got.DurationMS > int(time.Since(started).Milliseconds()) {
			t.Fatalf("turn elapsed %d", got.DurationMS)
		}
		got.DurationMS = 0
		if !reflect.DeepEqual(got, tc.Event) || !reflect.DeepEqual(tc.Turn.Metrics, before) {
			t.Errorf("%q: got %+v, want %+v", tc.Turn.Reason, got, tc.Event)
		}
	}
}

func TestWorkerCallbacks(t *testing.T) {
	log := &workerEventLog{}
	callbacks := container.NewWorkerEvents(log)
	const repo = "/repo"
	attempt := "attempt"
	id, err := callbacks.Preflight(repo, attempt)
	if err != nil || id != "recorded" || len(log.rows) != 1 {
		t.Fatalf("preflight %q %v", id, err)
	}
	preflight := log.rows[0]
	if preflight.Action != "turn_preflight" || preflight.Component != "codex_runner" || *preflight.Provider != "codex" || *preflight.IdempotencyKey != "attempt:reserve" || *preflight.CorrelationID != attempt || preflight.Workspace != repo || preflight.Repo != repo {
		t.Fatalf("preflight %+v", preflight)
	}
	started := time.Now().Add(-2 * time.Second)
	seconds := float64(started.UnixNano()) / float64(time.Second)
	next, err := callbacks.Finish(repo, runner.TurnResult{OK: true, PreflightEventID: &id}, seconds, &attempt)
	if err != nil || next != "recorded" || len(log.rows) != 2 {
		t.Fatalf("finish %q %v", next, err)
	}
	finish := log.rows[1]
	if finish.Action != "turn_complete" || *finish.IdempotencyKey != "attempt:finish" || *finish.PreflightEventID != id || finish.DurationMS < 1999 || finish.DurationMS > int(time.Since(started).Milliseconds())+1 {
		t.Fatalf("invalid finish %+v", finish)
	}
	denied := map[string]any{"ok": false, "dispatch_kind": "worker", "lease_id": "lease", "turn": map[string]any{"ok": true}, "failure": map[string]any{"phase": "audit", "code": "GIT_FENCE_DENY"}}
	if err := callbacks.Audit(repo, denied); err != nil || len(log.rows) != 3 || *log.rows[2].CorrelationID != "lease" {
		t.Fatalf("audit callback: %v %+v", err, log.rows)
	}
	log.err = errors.New("write failed")
	if id, err := callbacks.Preflight(repo, attempt); !errors.Is(err, log.err) || id != "" {
		t.Fatalf("reservation error: %q %v", id, err)
	}
	if id, err := callbacks.Finish(repo, runner.TurnResult{}, seconds, nil); err != nil || id != "" {
		t.Fatalf("diagnostic replaced decision: %q %v", id, err)
	}
	if err := callbacks.Audit(repo, denied); err != nil {
		t.Fatal(err)
	}
}

func TestTurnIdentityHandoff(t *testing.T) {
	attempt, preflight := "turn-1", "event-1"
	log := &workerEventLog{}
	turn := runner.TurnResult{OK: true, PreflightEventID: &preflight, Metrics: map[string]any{"items": 2}}
	container.RecordCodexTurnEvent(log, "/repo", turn, time.Now(), &attempt, "review-1")
	attempt, preflight = "turn-2", "event-2"
	turn.Metrics["items"] = 3
	container.RecordCodexTurnEvent(log, "/repo", turn, time.Now(), &attempt, "")
	if len(log.rows) != 2 || *log.rows[0].CorrelationID != "turn-1" || *log.rows[0].PreflightEventID != "event-1" || log.rows[0].Metrics["branch"] != "review-1" || log.rows[0].Metrics["items"] != 2 || log.rows[1].Metrics["branch"] != nil {
		t.Fatalf("identity changed or branch leaked: %+v", log.rows)
	}
}
