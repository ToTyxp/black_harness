package worktree_occ

import (
	"errors"
	"slices"
	"testing"

	"bbx-go/contracts/ports/worktree"
)

func TestLandingObligations(t *testing.T) {
	repo, _, run, item, row := landingScenario(t, true)
	base := run["base_sha"].(string)
	tip := row["pinned_oid"].(string)
	owners := map[string]bool{"one": true}
	slicesByID := run["slices"].(map[string]any)
	attempts := 0
	checks := landingChecks{verify: func(repo, tree string, commands []string, parallel *int) (map[string]worktree.VerifyResult, error) {
		attempts++
		if tree != tip || !slices.Equal(commands, []string{"check"}) {
			t.Fatalf("verification %q %v", tree, commands)
		}
		return map[string]worktree.VerifyResult{"check": {Command: "check", Reason: "FAILED", OutputTail: "broken", ExitCode: 1}}, nil
	}, memo: map[landingCheck]map[string]any{}}
	run["request"] = map[string]any{}
	_, err := checks.prepare(repo, run, base, false)
	journalError(t, err, "FAILED")
	out, err := checks.prepare(repo, run, base, true)
	if err != nil || out["partial"] != true || out["advanced"] != false || attempts != 1 || out["conflict_diagnostics"] == nil {
		t.Fatalf("handoff %#v %v calls %d", out, err, attempts)
	}
	delete(run, "request")
	run["partial_landed"] = map[string]any{"slice_heads": map[string]any{"old": base}, "commit_map": []any{map[string]any{"slice_id": "old", "source_oid": tip}}}
	slicesByID["old"] = item
	run["planned_slices"] = []any{"old", "one"}
	_, err = checks.prepare(repo, run, base, false)
	journalError(t, err, "SHARED_MERGE_VERIFY_FAILED")
	run["partial_landed"].(map[string]any)["shared_paths_merged"] = []any{"src/one"}
	if got, err := checks.prepareHandoff(repo, run, base, map[string]bool{}); err != nil || got["partial"] != true {
		t.Fatalf("discovery: %v %v", got, err)
	}
	if _, err := checks.prepare(repo, run, base, true); err != nil {
		t.Fatal(err)
	}
	broken := errors.New("verification unavailable")
	checks.memo = map[landingCheck]map[string]any{}
	checks.verify = func(string, string, []string, *int) (map[string]worktree.VerifyResult, error) { return nil, broken }
	if _, err := checks.prepare(repo, run, base, true); !errors.Is(err, broken) {
		t.Fatalf("missing verify error %v", err)
	}
	if _, err := checks.prepareHandoff(repo, run, base, map[string]bool{"src/one": true}); !errors.Is(err, broken) {
		t.Fatalf("handoff ignored verify error %v", err)
	}
	item["staged_round_id"] = "missing"
	if _, err := checks.failure(repo, tip, slicesByID, owners); err == nil {
		t.Fatal("accepted missing attempt")
	}
}

func TestLandingPreparationErrors(t *testing.T) {
	repo, _, run, item, row := landingScenario(t, true)
	base := run["base_sha"].(string)
	tip := row["pinned_oid"].(string)
	checks := landingChecks{}
	out, err := checks.prepare(repo, run, tip, true)
	if err != nil || out["conflict_diagnostics"] == nil || out["advanced"] != false {
		t.Fatalf("duplicate delta %v %v", out, err)
	}
	_, err = checks.prepare(repo, run, tip, false)
	journalError(t, err, "EMPTY_DELTA")
	_, err = checks.prepare(repo, run, "missing", false)
	journalError(t, err, "GIT_FAILED")
	run["partial_landed"] = map[string]any{"commit_map": []any{map[string]any{"source_oid": "missing"}}}
	_, err = checks.prepare(repo, run, base, false)
	journalError(t, err, "GIT_FAILED")
	delete(run, "partial_landed")
	item["pending_rebase"] = map[string]any{"x": 1}
	item["pending_f3_rebase"] = map[string]any{"x": 1}
	if _, err := stagedMembership(run, map[string]any{}, true); err == nil {
		t.Fatal("accepted conflicting rebases")
	}
}
