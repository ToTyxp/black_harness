package system_test

import (
	"bytes"
	"encoding/json"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
)

// Both branches use the same slice name. The run, branch instance and lease
// must still identify different deliveries, even after the child is removed.
func landBranchTask(w *workflow, run, base string) object {
	w.t.Helper()
	lease := w.submit(run, w.fixture.Gate)
	receipt := w.wait(lease, 0)
	tip := w.git(w.repo, "rev-parse", w.fixture.Target)
	if receipt["state"] != "ABSORBED" || receipt["lease_id"] != lease || receipt["run_id"] != run ||
		receipt["branch"] != w.fixture.Branch || receipt["landed_oid"] != tip || receipt["candidate_oid"] != tip ||
		w.git(w.repo, "rev-parse", tip+"^") != base {
		w.t.Fatalf("%s: landing receipt disagrees with Git: %v", run, receipt)
	}
	// Only probe a PID corroborated by this run, ticket and wait receipt.
	cold := w.cli(0, "status", run, "direct")["run"].(object)
	ticket := cold["slices"].(object)["direct"].(object)["lease"].(object)
	pid, ok := receipt["job_pid"].(float64)
	if !ok || pid <= 1 || float64(int(pid)) != pid || cold["camp_pid"] != pid || ticket["job_pid"] != pid ||
		cold["instance_id"] != receipt["instance_id"] || ticket["lease_id"] != lease || ticket["attempt_id"] != receipt["attempt_id"] {
		w.t.Fatalf("%s: unbound job host in wait receipt %v and ticket %v", run, receipt, ticket)
	}
	waitForProcessExit(w.t, int(pid))
	item := w.slice(run)
	released := item["lease"].(object)
	if item["host_released"] != true || released["state"] != "ABSORBED" || released["lease_id"] != lease {
		w.t.Fatalf("%s: host still owns lease %s after exit: %v", run, lease, item)
	}
	active := w.cli(0, "status", "--branch", w.fixture.Branch)["branches"].([]any)
	if len(active) != 1 {
		w.t.Fatalf("%s: unexpected branch list %v", run, active)
	}
	branch := active[0].(object)
	open, ok := branch["open_leases"].([]any)
	if !ok || len(open) != 0 || branch["instance_id"] != receipt["instance_id"] || branch["head_sha"] != tip {
		w.t.Fatalf("%s: unsettled branch after wait: %v", run, branch)
	}
	rounds := item["rounds"].([]any)
	if item["attempts_used"] != float64(0) || len(rounds) != 1 {
		w.t.Fatalf("%s: unexpected worker attempts or rounds: %v", run, item)
	}
	round := rounds[0].(object)
	if round["lease_id"] != lease || round["pinned_oid"] != tip || round["local_verify"].(object)["ok"] != true ||
		round["join_verify"].(object)["ok"] != true {
		w.t.Fatalf("%s: verification detached from landing: %v", run, round)
	}
	return receipt
}

func checkBranchMergeEvents(w *workflow, parent, child, merge object) {
	w.t.Helper()
	want := make(map[string]string)
	for _, step := range []struct {
		receipt object
		action  string
	}{{parent, "wait"}, {child, "wait"}, {merge, "merge_branch"}} {
		id, _ := step.receipt["preflight_event_id"].(string)
		if id == "" || want[id] != "" {
			w.t.Fatalf("missing or reused %s event ID %q", step.action, id)
		}
		want[id] = step.action
	}
	events := filepath.Join(w.root, "home", "logs", "events")
	files, err := os.ReadDir(events)
	workflowOK(w.t, err)
	for _, file := range files {
		if !strings.HasSuffix(file.Name(), ".jsonl") || !file.Type().IsRegular() {
			continue
		}
		data, err := os.ReadFile(filepath.Join(events, file.Name()))
		workflowOK(w.t, err)
		for _, line := range bytes.Split(bytes.TrimSpace(data), []byte{'\n'}) {
			var event object
			workflowOK(w.t, json.Unmarshal(line, &event))
			if event["action"] != "wait" && event["action"] != "merge_branch" {
				continue
			}
			id, _ := event["event_id"].(string)
			local, _ := event["local_only"].(object)
			if want[id] != event["action"] || event["component"] != "worktree_occ" ||
				event["exit_code"] != float64(0) || event["is_anomaly"] != false || local["repo"] != w.repo {
				w.t.Fatalf("unmatched delivery event %s", line)
			}
			delete(want, id)
		}
	}
	if len(want) != 0 {
		w.t.Fatalf("missing delivery events: %v", want)
	}
}

// Resolve the checkout before Git is allowed to run there. Require a child
// worktree of this exact fixture, not another checkout at the same commit.
func branchMergeCheckout(w *workflow, registration object, parentWT string) string {
	w.t.Helper()
	raw, _ := registration["child_wt"].(string)
	rel, err := filepath.Rel(w.root, raw)
	if err != nil || !filepath.IsLocal(rel) {
		w.t.Fatalf("child checkout outside fixture: %q", raw)
	}
	physical, err := filepath.EvalSymlinks(raw)
	workflowOK(w.t, err)
	rel, err = filepath.Rel(w.root, physical)
	if err != nil || !filepath.IsLocal(rel) || physical == w.repo || physical == parentWT ||
		filepath.Base(filepath.Dir(physical)) != "children" || registration["target_ref"] != w.fixture.Target {
		w.t.Fatalf("unexpected child checkout %q for %s", physical, w.fixture.Target)
	}
	if w.git(physical, "rev-parse", "--path-format=absolute", "--git-common-dir") != filepath.Join(w.repo, ".git") ||
		w.git(physical, "symbolic-ref", "HEAD") != w.fixture.Target {
		w.t.Fatalf("child checkout %q does not belong to %s", physical, w.fixture.Target)
	}
	return physical
}

// Matches the stale SHA and ordinary child handoff in the original
// test_parallel_children_review_sync_merge_and_gc. No main merge is requested.
func TestBBXOrdinaryBranchMerge(t *testing.T) {
	var f workflowFixture
	readBaseline(t, "workflow", &f)
	if f.Baseline != originalBBX || len(f.Inline) != 1 {
		t.Fatal("missing inline branch fixture")
	}
	w := newWorkflow(t, workflowCommands(t), f)
	parentWT := w.branch()
	parent := landBranchTask(w, "parent", w.base)
	first := parent["landed_oid"].(string)

	child := *w
	child.fixture.Branch = f.Branch + "--next"
	child.fixture.Target = f.Target + "--next"
	child.fixture.Gate = "test -s second.txt"
	child.fixture.Inline = []object{{
		"slice_id": "direct", "intent": "Write second result", "scope": object{"allowed": []string{"second.txt"}},
		"edits": []object{{"op": "create", "path": "second.txt", "new": "second\n"}},
	}}
	registration := w.cli(0, "branch", "--branch", child.fixture.Branch, "--base", f.Branch,
		"--goal", "Write second result", "--gate", child.fixture.Gate, "--protect", f.Protected)
	childWT := branchMergeCheckout(&child, registration, parentWT)
	if registration["contract"].(object)["base_ref"] != f.Target || w.git(childWT, "rev-parse", "HEAD") != first {
		t.Fatalf("child was not bound to the parent tip: %v", registration)
	}
	next := landBranchTask(&child, "child", first)
	second := next["landed_oid"].(string)
	if next["instance_id"] != registration["instance_id"] || parent["instance_id"] == next["instance_id"] || parent["lease_id"] == next["lease_id"] {
		t.Fatal("parent and child delivery identities overlap")
	}
	before := w.cli(0, "status")
	for _, tc := range []struct{ branch, code string }{{f.Branch, "NOT_A_SUBBRANCH"}, {child.fixture.Branch, "CHILD_SHA_MISMATCH"}} {
		failure := w.cli(1, "merge-branch", tc.branch, w.base)
		if failure["code"] != tc.code || failure["phase"] != "merge" || failure["exit_code"] != float64(1) ||
			failure["error"] != "refs/heads/"+tc.branch || !reflect.DeepEqual(before, w.cli(0, "status")) ||
			w.git(parentWT, "rev-parse", "HEAD") != first || w.git(childWT, "rev-parse", "HEAD") != second {
			t.Fatalf("rejected merge changed branch or run state: %v", failure)
		}
	}
	merged := w.cli(0, "merge-branch", child.fixture.Branch, second, "--cleanup")
	if merged["dest_ref"] != f.Target || merged["target_ref"] != child.fixture.Target || merged["verified_sha"] != second ||
		merged["parent_instance_id"] != parent["instance_id"] || merged["instance_id"] != next["instance_id"] ||
		merged["main_before"] != first || merged["parent_after"] != second || merged["main_after"] != second ||
		w.git(parentWT, "rev-parse", "HEAD") != second || w.git(parentWT, "status", "--porcelain") != "" {
		t.Fatalf("merge receipt disagrees with the parent checkout: %v", merged)
	}
	if _, err := os.Lstat(childWT); !os.IsNotExist(err) {
		t.Fatalf("child checkout survived cleanup: %v", err)
	}
	for path, want := range map[string]string{"result": f.Result, "second.txt": "second\n"} {
		data, err := os.ReadFile(filepath.Join(parentWT, path))
		workflowOK(t, err)
		if string(data) != want {
			t.Fatalf("parent %s = %q, want %q", path, data, want)
		}
	}
	recordPath, _ := merged["merge_record"].(string)
	relative, err := filepath.Rel(w.repo, recordPath)
	if err != nil || !filepath.IsLocal(relative) {
		t.Fatalf("invalid permanent record path %q", recordPath)
	}
	record, err := os.ReadFile(recordPath)
	workflowOK(t, err)
	var saved object
	workflowOK(t, json.Unmarshal(record, &saved))
	for _, key := range []string{"target_ref", "dest_ref", "verified_sha", "instance_id", "parent_instance_id", "main_before", "main_after", "merged_child", "run_ids", "slice_dispositions"} {
		if saved[key] == nil || !reflect.DeepEqual(saved[key], merged[key]) {
			t.Fatalf("permanent evidence mismatch for %s: %v", key, saved)
		}
	}
	evidence, _ := saved["merged_child"].(object)
	if evidence["verified_sha"] != second || evidence["parent_before"] != first || evidence["parent_after"] != second ||
		evidence["child_ref"] != child.fixture.Target || !reflect.DeepEqual(evidence["changed_files"], []any{"second.txt"}) {
		t.Fatalf("wrong child or files in permanent evidence: %v", evidence)
	}
	status := w.cli(0, "status")
	branches := status["branches"].([]any)
	if len(branches) != 1 || branches[0].(object)["instance_id"] != parent["instance_id"] || branches[0].(object)["head_sha"] != second ||
		status["total_runs"] != float64(2) || status["total_merges"] != float64(1) || !reflect.DeepEqual(saved["run_ids"], []any{"child"}) {
		t.Fatalf("wrong active branches or history: %v", status)
	}
	runs := map[string]object{}
	for _, raw := range status["runs"].([]any) {
		run := raw.(object)
		runs[run["run_id"].(string)] = run
	}
	if runs["parent"]["state"] != "landed" || runs["parent"]["landed_oid"] != first || runs["parent"]["merged_verified_sha"] != nil ||
		runs["child"]["state"] != "merged" || runs["child"]["landed_oid"] != second || runs["child"]["merged_verified_sha"] != second {
		t.Fatalf("cold run history lost the original landings: %v", runs)
	}
	checkBranchMergeEvents(w, parent, next, merged)
	if w.git(w.repo, "symbolic-ref", "HEAD") != f.Base || w.git(w.repo, "rev-parse", f.Base) != w.base {
		t.Fatal("main moved or primary checkout detached")
	}
	w.assertPrimaryUnchanged()
}
