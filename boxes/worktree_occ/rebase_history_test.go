package worktree_occ

import (
	"maps"
	"path/filepath"
	"testing"

	"bbx-go/contracts/primitives/jsonstrict"
)

func replayHistory(t *testing.T, base, target string) (map[string]any, map[string]any, map[string]any, map[string]any) {
	t.Helper()
	run, item := replayInput(base)
	spec := map[string]any{"instance_id": "I", "scope": map[string]any{"allowed": []any{"src/**"}}}
	digest, err := Digest(spec)
	if err != nil {
		t.Fatal(err)
	}
	pending := map[string]any{"generation": 2, "spec_version": 1, "old_base_sha": base, "old_head_sha": base, "target_tip": target, "old_staged_oid": nil, "spec_sha256": digest}
	row := map[string]any{"spec": spec, "generation": 2, "spec_version": 1, "dispatch_kind": "worker", "base_sha": target, "expected_head_sha": target, "round_id": "r1", "dynamic_read_pins": []any{}, "lease_id": "L"}
	item["spec"], item["rounds"], item["generation"] = spec, []any{row}, 2
	return run, item, pending, row
}

func TestRebaseRetirementProof(t *testing.T) {
	repo, base, target := replayTestRepo(t, "src/f", "start", "src/g", "after")
	run, item, pending, row := replayHistory(t, base, target)
	if n, err := rebaseEnd(item, pending); n != 1 || err != nil {
		t.Fatalf("end %d %v", n, err)
	}
	if tip, err := validatePendingReplay(repo, run, item, pending, true); tip != target || err != nil {
		t.Fatalf("valid retirement: %s %v", tip, err)
	}
	if _, _, err := recastSource(repo, run, item, pending); err != nil {
		t.Fatalf("source %#v", err)
	}
	bad := maps.Clone(pending)
	bad["spec_sha256"] = "spoiled"
	_, err := validatePendingReplay(repo, run, item, bad, true)
	requireRebaseError(t, err, "REBASE_INTERRUPTED")
	bad = maps.Clone(pending)
	bad["generation"] = 1
	if ok, err := matchesRebaseSource(repo, run, item, bad, false); ok || err != nil {
		t.Fatal("invalid generation")
	}
	bad = maps.Clone(pending)
	bad["old_staged_oid"] = base
	if ok, err := retirementMatches(repo, run, item, bad); !ok || err != nil {
		t.Fatalf("staged owner %v %v", ok, err)
	}
	bad = maps.Clone(pending)
	bad["old_head_sha"] = "other"
	if _, err := retirementMatches(repo, run, item, bad); err == nil {
		t.Fatal("unproven previous head")
	}
	row["round_id"] = "r7"
	if _, err := validatePendingReplay(repo, run, item, pending, true); err == nil {
		t.Fatal("missing contiguous replay")
	}
	row["round_id"] = "r1"
	row["spec"] = map[string]any{"unserializable": make(chan int)}
	if _, err := rebaseEnd(item, pending); err == nil {
		t.Fatal("unencodable spec")
	}
	run, item, pending, _ = replayHistory(t, target, base)
	_, err = validatePendingReplay(repo, run, item, pending, false)
	requireRebaseError(t, err, "REBASE_INTERRUPTED")
	if _, err := validatePendingReplay(filepath.Join(repo, "missing"), run, item, pending, false); err == nil {
		t.Fatal("lost repository")
	}
	run, item, pending, _ = replayHistory(t, base, target)
	delete(pending, "old_staged_oid")
	item["wt_real"] = filepath.Join(repo, "worker")
	pending["archive"] = filepath.Join(repo, ".recast-S-g2")
	pending["patch_exported"] = false
	if _, err := validatePendingReplay(repo, run, item, pending, true); err != nil {
		t.Fatal(err)
	}
	if _, err := validatePendingReplay(repo, run, item, pending, false); err == nil {
		t.Fatal("published older archive")
	}
}

func TestRebaseRetirementAcrossGenerations(t *testing.T) {
	repo, base, target := replayTestRepo(t, "src/f", "start", "src/g", "next")
	run, item := replayInput(base)
	original := exportForRebase(t, repo, run, item, map[string]any{"op": "replace", "path": "src/f", "new": "new\n"}, "src/**")
	source := item["head_sha"]
	spec := roundObject(item["spec"])
	digest, err := Digest(spec)
	if err != nil {
		t.Fatal(err)
	}
	pending := map[string]any{"generation": 2, "spec_version": 1, "old_base_sha": base, "old_head_sha": source, "target_tip": target, "old_staged_oid": nil, "spec_sha256": digest}
	row := map[string]any{"spec": spec, "generation": 2, "spec_version": 1, "dispatch_kind": "worker", "base_sha": target, "expected_head_sha": target, "round_id": "r2", "dynamic_read_pins": []any{}}
	item["rounds"], item["generation"] = []any{original, row}, 2
	if ok, err := retirementMatches(repo, run, item, pending); err != nil || !ok {
		t.Fatalf("owner %v %#v", ok, err)
	}
	original["candidate_delta"] = map[string]any{}
	if _, err := retirementMatches(repo, run, item, pending); err == nil {
		t.Fatal("accepted modified original")
	}
}

func rejectedReplay(base string, spec map[string]any) map[string]any {
	metrics := map[string]any{"authorized_attempt_ids": []any{}, "started_attempt_ids": []any{}, "unknown_attempt_ids": []any{}}
	turn := map[string]any{"ok": false, "reason": "busy", "metrics": metrics, "deliverables": []any{}, "started_attempt_ids": []any{}}
	return map[string]any{"round_id": "r2", "generation": 2, "lease_id": "L2", "spec": spec, "spec_version": 1,
		"state": "finished", "ended_at": "now", "ok": false, "staged": false, "base_sha": base, "expected_head_sha": base,
		"head_sha": base, "delta_commits": []any{}, "turn": turn, "reason": "busy", "dispatch_kind": "worker",
		"attempt_state": "rejected", "attempt_states": map[string]any{}, "attempt_no": 1, "fence_ok": nil}
}

func TestRebaseDenialChain(t *testing.T) {
	run, item, pending, first := replayHistory(t, "base", "target")
	next := rejectedReplay("base", roundObject(item["spec"]))
	item["rounds"] = []any{first, next}
	check := func(want bool) {
		t.Helper()
		if ok, err := matchesHistory(run, item, pending, 1, "original"); err != nil || ok != want {
			t.Fatalf("expected %v, got %v, %v \n%+v", want, ok, err, item)
		}
	}
	check(true)
	next["generation"] = 1
	check(false)
	next["generation"] = 2
	next["lease_id"] = "L"
	check(false)
	next["lease_id"] = "L2"
	next["staged"] = true
	check(false)
	next["staged"] = false
	next["dynamic_read_pins"] = []any{}
	check(false)
	delete(next, "dynamic_read_pins")
	next["generation"], item["generation"] = 3, 3
	check(false)
	item["recast_after_round_id"] = "r1"
	record := map[string]any{"previous_head_sha": "base", "previous_head_source": "ledger"}
	item["recasts"] = []any{record}
	check(true)
	record["previous_head_sha"] = "wrong"
	check(false)
	record["previous_head_sha"] = "base"
	next["generation"] = 2
	item["recast_after_round_id"] = "r2"
	check(true)
	run["request"] = true
	check(false)
	next["dispatch_kind"] = "reverify"
	next["fence_ok"] = false
	next["pinned_oid"], next["candidate_round_id"] = "commit", "original"
	next["expected_head_sha"], next["head_sha"] = "commit", "commit"
	next["failure"] = map[string]any{"phase": "audit", "code": "busy"}
	next["turn"] = map[string]any{"ok": true, "worker_state": "completed", "metrics": map[string]any{}, "deliverables": []any{}, "started_attempt_ids": []any{}}
	delete(next, "attempt_state")
	delete(next, "attempt_states")
	if !rejectedRound(next, "base", "commit", "original", 0) {
		t.Fatal("valid auditable rejection missing")
	}
}

func TestRebaseRecoveryOwnership(t *testing.T) {
	run, item, pending, first := replayHistory(t, "base", "target")
	lease := map[string]any{"generation": 1, "lease_id": "L", "state": "ESCALATED", "write_scope": []any{"src/**"}, "slice_id": "S", "run_id": "R", "instance_id": "I", "branch": "main", "attempt_id": "first", "pool_instance_id": nil, "turn_id": nil, "thread_id": nil, "candidate_oid": nil, "manifest_sha256": nil}
	item["recovery"] = lease
	for _, generation := range []int{0, 1, 2} {
		first["generation"] = generation
		if ok, err := recoveryMatches(run, item, pending); err != nil || ok {
			t.Fatalf("unproven owner %d %+v", generation, err)
		}
	}
	first["generation"] = 1
	first["budget"] = map[string]any{"attempt_id": "first"}
	if ok, err := recoveryMatches(run, item, pending); err != nil || !ok {
		t.Fatalf("initial authorization %v", err)
	}
	first["generation"] = 2
	item["host_released"] = true
	if ok, err := recoveryMatches(run, item, pending); err != nil || !ok {
		t.Fatalf("unstarted recovery %v", err)
	}
	lease["request_id"] = "ticket"
	ticket := LeaseBinding(lease)
	ticket["binding"] = maps.Clone(ticket)
	run["request"] = map[string]any{"request_id": "ticket", "receipt": map[string]any{"tickets": []any{ticket}}}
	second := rejectedReplay("base", roundObject(first["spec"]))
	second["generation"] = 3
	item["rounds"], item["generation"] = []any{first, second}, 3
	if valid, err := matchesHistory(run, item, pending, 1, ""); !valid || err != nil {
		t.Fatalf("manual generation counter %v %v", valid, err)
	}
	lease["write_scope"] = []any{"../bad"}
	if _, err := recoveryMatches(run, item, pending); err == nil {
		t.Fatal("invalid escalated scope")
	}
	lease["write_scope"] = true
	if _, err := recoveryMatches(run, item, pending); err == nil {
		t.Fatal("malformed scope")
	}
}

// Rejected worker rounds must be the exact successor of the stored balance,
// including when the two values decode to different Go integer types.
func TestRebaseRejectedAttemptBoundary(t *testing.T) {
	for _, tc := range []struct {
		used, next string
		want       bool
	}{
		{"9223372036854775806", "9223372036854775807", true},
		{"9223372036854775807", "9223372036854775808", true},
		{"9223372036854775808", "9223372036854775809", true},
		{"9223372036854775807", "-9223372036854775808", false},
		{"9223372036854775808", "1", false},
		{"9223372036854775808", "9223372036854775808", false},
	} {
		run, item, pending, first := replayHistory(t, "base", "target")
		next := rejectedReplay("base", roundObject(item["spec"]))
		item["rounds"] = []any{first, next}
		wire, err := jsonstrict.Decode([]byte("[" + tc.used + "," + tc.next + "]"))
		if err != nil {
			t.Fatal(err)
		}
		balances := wire.([]any)
		item["attempts_used"], next["attempt_no"] = balances[0], balances[1]
		if got, err := matchesHistory(run, item, pending, 1, "original"); err != nil || got != tc.want {
			t.Errorf("used=%s next=%s: got %v %v, want %v", tc.used, tc.next, got, err, tc.want)
		}
	}
}
