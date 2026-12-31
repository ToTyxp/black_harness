package cli

import (
	"encoding/json"
	"errors"
	"math"
	"os"
	"reflect"
	"testing"

	"bbx-go/assembly/container"
	"bbx-go/contracts/cli/grammar"
	"bbx-go/contracts/ports/ledger"
	"bbx-go/contracts/ports/runner"
	"bbx-go/contracts/ports/worktree"
	"bbx-go/contracts/primitives/jsonstrict"
)

type statusRunner struct {
	runner.CodexRunnerPort
	probe runner.ProbeSnapshot
	pool  runner.PoolLiveSnapshot
	err   error
}

func (r statusRunner) Probe() (runner.ProbeSnapshot, error)                 { return r.probe, r.err }
func (r statusRunner) ReadPoolLiveStatus() (runner.PoolLiveSnapshot, error) { return r.pool, r.err }

type statusLedger struct {
	ledger.FactLedgerPort
	requested int
	stats     ledger.LedgerStatsSummary
	err       error
}

func (l *statusLedger) SummarizeRecent(workspace string, limit int) (ledger.LedgerStatsSummary, error) {
	if workspace != "" {
		return ledger.LedgerStatsSummary{}, errors.New("global stats scoped to a workspace")
	}
	l.requested = limit
	return l.stats, l.err
}

type statusOcc struct {
	worktree.WorktreeOccPort
	options worktree.StatusOptions
	repo    string
	err     error
}

func (o *statusOcc) Status(repo string, options worktree.StatusOptions) (map[string]any, error) {
	o.repo, o.options = repo, options
	return map[string]any{"branches": []any{map[string]any{"branch": "feat/topic"}}}, o.err
}

func TestCLIStatusContract(t *testing.T) {
	var fixture struct {
		Baseline string
		Cases    []struct {
			Profile                     string
			History, Probe, Pool, Stats bool
			Repo                        any
			Code                        int
			Payload                     json.RawMessage
			HistoryArg                  *bool `json:"history_arg"`
			Limit                       int
		}
	}
	raw, err := os.ReadFile("../../tests/fixtures/cli_status.json")
	if err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(raw, &fixture); err != nil {
		t.Fatal(err)
	}
	if fixture.Baseline != "34b70c13aa33e8052f001f2d97695b91aea87f88" || len(fixture.Cases) == 0 {
		t.Fatal("missing status oracle")
	}
	speed, ratio := 7.5, 0.5
	pool := runner.PoolLiveSnapshot{Running: true, ActiveTurns: 3, SnapshotRoot: "private", Error: "hidden", RecentTokPerSec: &speed, CacheHitRate: &ratio, LiveTurns: []map[string]any{
		{"repo": "/repo", "session_id": "private", "turn_id": "t1"}, {"repo": "/repo", "session_id": "repo-only"}, {"session_id": "global", "step_count": 4},
	}}
	ports := statusRunner{pool: pool, probe: runner.ProbeSnapshot{ProxyOK: true, CodexBin: "bin", Pool: &pool, Detail: "test"}}
	for _, c := range fixture.Cases {
		log := &statusLedger{stats: ledger.LedgerStatsSummary{TotalEvents: 7, AnomalyCount: 1, RecentAnomalies: []map[string]any{{"kind": "one"}}}}
		occ := &statusOcc{}
		rt := &container.RuntimeContainer{Runner: ports, OCC: occ, Ledger: log}
		args := grammar.Namespace{Command: "status", Values: map[string]any{"output_profile": c.Profile, "repo": c.Repo, "history": c.History, "stats": c.Stats, "probe": c.Probe, "pool": c.Pool}}
		got, code, err := HandleStatus(rt, args)
		want, decodeErr := jsonstrict.Decode(c.Payload)
		if err != nil || decodeErr != nil || code != c.Code || !reflect.DeepEqual(got, want) {
			t.Errorf("status %v: got %v %d %v want %v %d", args, got, code, err, want, c.Code)
		}
		if !reflect.DeepEqual(occ.options.IncludeHistory, c.HistoryArg) || log.requested != c.Limit {
			t.Errorf("history %v limit %d", occ.options.IncludeHistory, log.requested)
		}
		if pool.LiveTurns[0]["session_id"] != "private" {
			t.Fatal("status mutated the live pool")
		}
	}
}

func TestCLIStatusOptions(t *testing.T) {
	args, err := grammar.Parse([]string{"bbx", "status", "/repo", "run", "s"})
	if err != nil {
		t.Fatal(err)
	}
	o := &statusOcc{}
	if _, code, err := HandleStatus(&container.RuntimeContainer{OCC: o}, args); err != nil || code != 0 || o.repo != "/repo" || *o.options.RunID != "run" || *o.options.SliceID != "s" {
		t.Fatalf("options %+v code %d %v", o, code, err)
	}
	args = grammar.Namespace{Values: map[string]any{"probe": true}}
	out, code, err := HandleStatus(&container.RuntimeContainer{Runner: statusRunner{probe: runner.ProbeSnapshot{OK: true}}}, args)
	if err != nil || code != 0 || out["pool"] != nil || out["ok"] != true {
		t.Fatalf("probe %+v %d %v", out, code, err)
	}
}

func TestCLIStatusFailures(t *testing.T) {
	marker := errors.New("dependency failed")
	bad := runner.PoolLiveSnapshot{ActiveTurns: -1}
	nan := math.NaN()
	for _, tc := range []struct {
		args map[string]any
		rt   container.RuntimeContainer
	}{
		{map[string]any{"probe": true}, container.RuntimeContainer{Runner: statusRunner{err: marker}}},
		{map[string]any{"probe": true}, container.RuntimeContainer{Runner: statusRunner{probe: runner.ProbeSnapshot{Pool: &bad}}}},
		{map[string]any{"stats": true}, container.RuntimeContainer{Runner: statusRunner{}, Ledger: &statusLedger{err: marker}}},
		{map[string]any{"stats": true}, container.RuntimeContainer{Runner: statusRunner{}, Ledger: &statusLedger{stats: ledger.LedgerStatsSummary{AvgTokPerSec: &nan}}}},
		{map[string]any{"repo": "/repo"}, container.RuntimeContainer{OCC: &statusOcc{err: marker}}},
		{nil, container.RuntimeContainer{Runner: statusRunner{err: marker}}},
		{nil, container.RuntimeContainer{Runner: statusRunner{pool: bad}}},
	} {
		if payload, code, err := HandleStatus(&tc.rt, grammar.Namespace{Values: tc.args}); err == nil || payload != nil || code == 0 {
			t.Errorf("%v: failure hidden, %v %v %d", tc.args, err, payload, code)
		}
	}
}
