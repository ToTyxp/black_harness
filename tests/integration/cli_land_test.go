package integration

import (
	"errors"
	"testing"

	"bbx-go/assembly/cli"
	"bbx-go/assembly/container"
	"bbx-go/assembly/ledger"
	"bbx-go/contracts/cli/grammar"
	"bbx-go/contracts/ports/worktree"
)

type cliPartialLanding struct{ worktree.WorktreeOccPort }

func (cliPartialLanding) LandBatch(repo, run string, handoff bool) (map[string]any, error) {
	if !handoff || run != "batch" || repo != "/repo" {
		return nil, errors.New("lost landing options")
	}
	return map[string]any{"partial": true, "advanced": false, "pending_slices": []string{"pending"}}, nil
}

func TestCLILandEvidence(t *testing.T) {
	raw, err := grammar.Parse([]string{"bbx", "land-batch", "/repo", "batch", "--handoff"})
	if err != nil {
		t.Fatal(err)
	}
	args, err := grammar.DecodeNamespace(raw)
	if err != nil {
		t.Fatal(err)
	}
	rt := &container.RuntimeContainer{OCC: cliPartialLanding{}, Ledger: ledger.New(t.TempDir())}
	result, code, err := cli.HandleLandBatch(rt, args)
	if err != nil || code != 0 || result["ok"] != true || result["partial"] != true || result["advanced"] != false || result["preflight_event_id"] == nil {
		t.Fatalf("bad partial landing receipt: %v %d %v", result, code, err)
	}
	stats, err := rt.Ledger.SummarizeRecent("/repo", 1)
	if err != nil || stats.TotalEvents != 1 || stats.AnomalyCount != 0 {
		t.Fatalf("wrong landing evidence: %+v %v", stats, err)
	}
}
