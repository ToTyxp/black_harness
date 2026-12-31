package integration

import (
	"testing"
	"time"

	"bbx-go/assembly/container"
	"bbx-go/assembly/ledger"
	"bbx-go/contracts/ports/runner"
)

func TestWorkerAttemptEvidence(t *testing.T) {
	log := ledger.New(t.TempDir())
	callbacks := container.NewWorkerEvents(log)
	attempt := "attempt-one"
	const repo = "/project"
	started := float64(time.Now().UnixNano()) / float64(time.Second)
	var reserveID, finishID string
	for i := range 2 {
		id, err := callbacks.Preflight(repo, attempt)
		if err != nil || id == "" {
			t.Fatalf("reserve: %q %v", id, err)
		}
		turn := runner.TurnResult{ExitCode: 75, Reason: "turn_timeout", PreflightEventID: &id}
		done, err := callbacks.Finish(repo, turn, started, &attempt)
		if err != nil || done == "" || done == id {
			t.Fatalf("finish: %q %v", done, err)
		}
		if i == 0 {
			reserveID, finishID = id, done
		} else if reserveID != id || finishID != done {
			t.Fatalf("replayed attempt changed IDs: %s/%s vs %s/%s", reserveID, finishID, id, done)
		}
	}
	stats, err := log.SummarizeRecent(repo, 4)
	if err != nil || stats.TotalEvents != 2 || stats.AnomalyCount != 1 || len(stats.RecentAnomalies) != 1 || stats.RecentAnomalies[0]["anomaly_type"] != "TURN_TIMEOUT" {
		t.Fatalf("attempt deduplication: %+v %v", stats, err)
	}
	if present, err := log.HasPreflightEvent(reserveID); err != nil || !present {
		t.Fatalf("missing preflight link %s: %t %v", reserveID, present, err)
	}
}
