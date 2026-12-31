package worktree_occ

import (
	"encoding/json"
	"errors"
	"strings"
	"testing"

	"bbx-go/contracts/ports/runner"
	"bbx-go/contracts/primitives/batchedits"
	"bbx-go/vocab"
)

func roundFailure(t *testing.T, err error, code string) {
	t.Helper()
	var domain *vocab.BbxError
	if !errors.As(err, &domain) || domain.Code != code {
		t.Fatalf("expected %s, got %v", code, err)
	}
}

func TestOCCRoundRulesContract(t *testing.T) {
	fixture, err := ReadJSON("../../tests/fixtures/occ_round_rules.json")
	if err != nil {
		t.Fatal(err)
	}
	cases := fixture["cases"].([]any)
	if len(cases) != 4 || fixture["baseline"] != "34b70c13aa33e8052f001f2d97695b91aea87f88" {
		t.Fatal("missing round cases")
	}
	for _, raw := range cases {
		tc := raw.(map[string]any)
		result := ResumableTurnSessionID(tc["attempt"].(map[string]any))
		if budgetValue(result) != tc["want"] {
			t.Fatalf("session %v expected %v", budgetValue(result), tc["want"])
		}
	}
	session := "worker"
	turn := roundTurnData(runner.TurnResult{OK: true, SessionID: &session, Edits: []batchedits.BatchEdit{{Op: "delete", Path: "gone"}}, Metrics: map[string]any{"usage": 7}})
	if turn["session_id"] != "worker" || len(turn["deliverables"].([]any)) != 1 || turn["deliverables"].([]any)[0].(map[string]any)["op"] != "delete" {
		t.Fatal(turn)
	}
	if roundPoolLost(turn) {
		t.Fatal("normal completion marked lost")
	}
	turn["pool_instance_id"] = "pool"
	turn["pool_exited"] = true
	if !roundPoolLost(turn) {
		t.Fatal("missing pool exit")
	}
	turn["stop_unconfirmed"] = true
	if roundPoolLost(turn) {
		t.Fatal("premature release while stop uncertain")
	}
}

func TestRoundPolicyAndPreflight(t *testing.T) {
	run := map[string]any{"branch_contract": map[string]any{"frozen_model": "fixed", "goal": "objective"}, "goal": "objective"}
	spec := map[string]any{"intent": "test", "verify_cmd": "go test", "scope": map[string]any{"allowed": []any{"a"}, "protected": []any{}}}
	item := map[string]any{"rounds": []any{}, "slice_id": "S", "spec": spec}
	policy, err := workerPolicy(RoundRequest{}, run, item)
	if err != nil || *policy.Model != "fixed" {
		t.Fatalf("policy %+v %v", policy, err)
	}
	effort := "invalid"
	_, err = workerPolicy(RoundRequest{Effort: &effort}, run, item)
	roundFailure(t, err, "INVALID_EFFORT")
	number := json.Number("2")
	_, err = validateRoundPreflight(run, item, &number, false)
	roundFailure(t, err, "ROUND_CONFLICT")
	_, err = validateRoundPreflight(run, item, nil, true)
	roundFailure(t, err, "NO_ROUND_TO_CONTINUE")
	attempt := map[string]any{"owner_pid": 1}
	item["rounds"] = []any{attempt}
	_, err = validateRoundPreflight(run, item, &number, false)
	roundFailure(t, err, "ROUND_CONFLICT")
	if n, err := validateRoundPreflight(run, item, nil, true); err != nil || n != 1 {
		t.Fatalf("expected one round, got %d %v", n, err)
	}
	spec["verify_cmd"] = ""
	_, err = validateRoundPreflight(run, item, nil, false)
	roundFailure(t, err, "SPEC_INCOMPLETE")
	stopAttempt(attempt)
	if attempt["owner_pid"] != nil || attempt["ended_at"] == nil {
		t.Fatal(attempt)
	}
	attempt["ended_at"] = "frozen"
	stopAttempt(attempt)
	if attempt["ended_at"] != "frozen" {
		t.Fatal("overwrote original stop time")
	}
}

func TestRoundSessionRecovery(t *testing.T) {
	if canContinueWork(nil) {
		t.Fatal("no session")
	}
	row := map[string]any{"round_id": "r1", "session_id": "A", "summary": "repair"}
	item := map[string]any{"session_id": "A"}
	resume, note, err := resumeRound(item, row, true, false)
	if err != nil || !resume || note == nil || !strings.Contains(*note, "repair") {
		t.Fatalf("resume %v %v %v", resume, note, err)
	}
	row["summary"] = make(chan int)
	if _, _, err := resumeRound(item, row, true, false); err == nil {
		t.Fatal("unencodable retry")
	}
	row["reason"] = "GIT_FENCE_DENY"
	if resume, _, err := resumeRound(item, row, true, false); err != nil || resume {
		t.Fatal("resumed rejected round")
	}
	row["recovery_error"] = map[string]any{"code": "REBUILD", "phase": "audit", "error": "unsafe"}
	_, _, err = resumeRound(item, row, true, false)
	roundFailure(t, err, "REBUILD")
	item["recast_after_round_id"] = "r1"
	if resume, _, err := resumeRound(item, row, true, false); err != nil || resume {
		t.Fatal("resumed after recast")
	}
}

func TestRoundReverification(t *testing.T) {
	spec := map[string]any{"intent": "task", "scope": map[string]any{"allowed": []any{"x"}}, "verify_cmd": "new"}
	item := map[string]any{"slice_id": "S", "spec": spec, "rounds": []any{}, "head_sha": "base"}
	deny := func(part string) {
		t.Helper()
		if canReverify(item, "base") || !strings.Contains(reverifyDenial(item, "base"), part) {
			t.Fatalf("expected %q, got %s", part, reverifyDenial(item, "base"))
		}
	}
	deny("HEAD is at")
	item["head_sha"] = "commit"
	deny("No worker")
	frozen := map[string]any{"intent": "task", "scope": map[string]any{"allowed": []any{"x"}}, "verify_cmd": "initial"}
	turn := map[string]any{"ok": false, "worker_state": "blocked"}
	worker := map[string]any{"round_id": "r1", "turn": turn, "spec": frozen}
	item["rounds"] = []any{worker, map[string]any{"dispatch_kind": "reverify"}}
	deny("no successful blocked")
	turn["ok"] = true
	deny("no audited commit")
	worker["fence_ok"] = true
	worker["pinned_oid"] = "commit"
	spec["intent"] = "other"
	deny("intent or scope")
	spec["intent"] = "task"
	spec["verify_cmd"] = "initial"
	deny("unchanged")
	spec["verify_cmd"] = "fixed"
	if !canReverify(item, "base") {
		t.Fatal("fixed verifier at audited blocked head rejected")
	}
	turn["worker_state"] = "completed"
	if !canReverify(item, "base") {
		t.Fatal("audited completion rejected")
	}
	worker["base_sha"] = "different"
	deny("no successful blocked")
}

func TestRoundConflictPreservesDecimal(t *testing.T) {
	for _, tc := range []struct {
		expected json.Number
		rounds   int
		found    string
	}{
		{"0", 0, "None"}, {"9223372036854775808", 0, "None"}, {"9223372036854775808", 2, "2"},
		{json.Number(strings.Repeat("9", 4300)), 1, "1"},
	} {
		item := map[string]any{"rounds": make([]any, tc.rounds)}
		_, err := validateRoundPreflight(nil, item, &tc.expected, true)
		var domain *vocab.BbxError
		want := "Expected " + tc.expected.String() + ", found " + tc.found
		if !errors.As(err, &domain) || domain.Phase != "round" || domain.Code != "ROUND_CONFLICT" || domain.Message != want || domain.ExitCode != 1 {
			t.Fatalf("expected %q, got %v", want, err)
		}
	}
}
