package ledger_test

import (
	"encoding/json"
	"os"
	"reflect"
	"slices"
	"testing"

	"bbx-go/contracts/ports/ledger"
)

func TestLedgerPortContract(t *testing.T) {
	data, err := os.ReadFile("../../../tests/fixtures/ledgerport.json")
	if err != nil {
		t.Fatal(err)
	}
	var f struct {
		Cases []struct {
			Event, Summary                 map[string]any
			Providers, Components, Actions []string
			AnomalyTypes                   []string `json:"anomaly_types"`
		}
	}
	if err := json.Unmarshal(data, &f); err != nil {
		t.Fatal(err)
	}
	first, second := f.Cases[0], f.Cases[1]
	for _, tc := range []struct {
		values func() []string
		valid  func(string) bool
		want   []string
	}{
		{ledger.ValidProviders, ledger.IsValidProvider, first.Providers},
		{ledger.ValidComponents, ledger.IsValidComponent, first.Components},
		{ledger.ValidActions, ledger.IsValidAction, first.Actions},
		{ledger.ValidAnomalyTypes, ledger.IsValidAnomalyType, first.AnomalyTypes},
	} {
		got := tc.values()
		if !slices.Equal(got, tc.want) || tc.valid("unknown") || tc.valid("") {
			t.Fatalf("allowlist %q, want %q", got, tc.want)
		}
		got[0] = "unknown"
		for _, v := range tc.want {
			if !tc.valid(v) {
				t.Errorf("lost allowed value %q", v)
			}
		}
	}
	pre, key, corr, provider := "pre", "key", "link", "codex"
	rate, hit := 2.5, 0.75
	event := ledger.FactEventInput{
		Component: "security_guard", Action: "pre_tool_deny", ExitCode: 2, IsAnomaly: true, AnomalyType: "SUBAGENT_GUARD_DENY",
		Workspace: "root", Repo: "repo", ConversationID: "convo", TranscriptPath: "trace", RawDiag: "denied", DurationMS: 71,
		Metrics: map[string]any{"n": 3}, PreflightEventID: &pre, MergeTelemetry: map[string]any{"merged": false},
		IdempotencyKey: &key, CorrelationID: &corr, Provider: &provider,
	}
	summary := ledger.NewLedgerStatsSummary(1, 1)
	summary.RecentAnomalies = []map[string]any{{"action": "pre_tool_deny"}}
	summary.AvgTokPerSec, summary.CacheHitRate = &rate, &hit
	for _, tc := range []struct {
		value any
		want  map[string]any
	}{
		{ledger.NewFactEventInput("bbx_cli", "probe", 0), first.Event},
		{ledger.NewLedgerStatsSummary(0, 0), first.Summary},
		{event, second.Event}, {summary, second.Summary},
	} {
		b, err := json.Marshal(tc.value)
		if err != nil {
			t.Fatal(err)
		}
		var got map[string]any
		if err := json.Unmarshal(b, &got); err != nil || !reflect.DeepEqual(got, tc.want) {
			t.Fatalf("got %s (%v), want %v", b, err, tc.want)
		}
	}
}
