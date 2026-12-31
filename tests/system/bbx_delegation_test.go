package system_test

import (
	"errors"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"syscall"
	"testing"
	"time"
)

// Only probe the job ID returned by the isolated CLI. Signal zero never
// interrupts the worker. The release receipt alone does not prove process exit.
func awaitDeputyExit(t *testing.T, receipt object) {
	t.Helper()
	pid, ok := receipt["job_pid"].(float64)
	if !ok || pid <= 1 || float64(int(pid)) != pid {
		t.Fatalf("no valid job PID: %v", receipt)
	}
	deadline := time.Now().Add(workflowJobTimeout)
	for {
		err := syscall.Kill(int(pid), 0)
		if errors.Is(err, syscall.ESRCH) {
			return
		}
		if err != nil || time.Now().After(deadline) {
			t.Fatalf("delegated job %v did not exit: %v", pid, err)
		}
		time.Sleep(workflowStatusPoll)
	}
}

func openDeputyCheckout(w *workflow) (object, string) {
	w.t.Helper()
	f := w.fixture
	const deputy = "writer"
	branch := f.Branch + "--dep-" + deputy
	opened := w.cli(0, "delegate", "--action", "open", "--branch", f.Branch, "--deputy-id", deputy,
		"--allow", "result,spare", "--goal", f.Goal, "--gate", f.Gate)
	id, _ := opened["delegation_id"].(string)
	parentID, _ := opened["parent_instance_id"].(string)
	childID, _ := opened["child_instance_id"].(string)
	if strings.TrimSpace(parentID) == "" || strings.TrimSpace(childID) == "" || parentID == childID {
		w.t.Fatalf("expected distinct parent and deputy instances: %v", opened)
	}
	child, _ := opened["child_wt"].(string)
	if id == "" || opened["state"] != "ACTIVE" || opened["parent_branch"] != f.Branch ||
		opened["child_branch"] != branch || opened["generation"] != float64(1) || opened["base_sha"] != w.base ||
		!reflect.DeepEqual(opened["write_scope"], []any{"result", "spare"}) || !reflect.DeepEqual(opened["protect"], []any{f.Protected}) {
		w.t.Fatalf("invalid delegation: %v", opened)
	}
	header, _ := opened["lock_header"].(string)
	if !strings.Contains(header, "branch="+branch+" parent="+f.Branch+" delegation="+id+" gen=1") {
		w.t.Fatalf("unbound deputy header: %s", header)
	}
	actual, err := filepath.EvalSymlinks(child)
	workflowOK(w.t, err)
	relative, err := filepath.Rel(w.root, actual)
	workflowOK(w.t, err)
	if !filepath.IsLocal(relative) || actual == w.repo || w.git(child, "rev-parse", "HEAD") != w.base ||
		w.git(child, "symbolic-ref", "HEAD") != "refs/heads/"+branch {
		w.t.Fatalf("invalid deputy checkout: %s", actual)
	}
	return opened, child
}

func checkDeputyScope(w *workflow, opened object, child string) {
	w.t.Helper()
	branch := opened["child_branch"].(string)
	narrowed := w.cli(0, "delegate", "--action", "shrink", "--branch", branch, "--allow", "result")
	if narrowed["delegation_id"] != opened["delegation_id"] || narrowed["generation"] != opened["generation"] ||
		!reflect.DeepEqual(narrowed["write_scope"], []any{"result"}) {
		w.t.Fatalf("scope change lost the grant: %v", narrowed)
	}
	denied := []object{{
		"slice_id": "outside", "intent": "Write removed path", "scope": object{"allowed": []string{"spare"}},
		"edits": []object{{"op": "create", "path": "spare", "new": "no\n"}}, "verify_cmd": "test -s spare",
	}}
	rejected := w.cli(1, "submit", "--branch", branch, "--request-id", "outside", "--run-id", "outside", "--slices", workflowJSON(w.t, denied))
	if rejected["code"] != "OUTSIDE_DELEGATION_SCOPE" || rejected["phase"] != "delegate" {
		w.t.Fatalf("expected delegation scope refusal: %v", rejected)
	}
	if status := w.cli(0, "status"); status["total_runs"] != float64(0) {
		w.t.Fatalf("refused request created a run: %v", status)
	}
	if _, err := os.Stat(filepath.Join(child, "spare")); !os.IsNotExist(err) || w.git(child, "rev-parse", "HEAD") != w.base {
		w.t.Fatalf("refused request changed child: %v", err)
	}
}

func checkDeputyDelivery(w *workflow, opened object, parent, child string) string {
	w.t.Helper()
	deputy := *w
	deputy.fixture.Branch = opened["child_branch"].(string)
	lease := deputy.submit("delivery", w.fixture.Gate)
	ready := deputy.wait(lease, 0)
	awaitDeputyExit(w.t, ready)
	tip := w.git(child, "rev-parse", "HEAD")
	if tip == w.base || ready["state"] != "ABSORBED" || ready["lease_id"] != lease ||
		ready["candidate_oid"] != tip || ready["landed_oid"] != tip || ready["run_id"] != "delivery" ||
		ready["instance_id"] != opened["child_instance_id"] || ready["branch"] != deputy.fixture.Branch {
		w.t.Fatalf("worker receipt disagrees with child HEAD: %v", ready)
	}
	for _, key := range []string{"local_verify", "join_verify"} {
		result, ok := ready[key].(object)
		if !ok || result["ok"] != true || result["command"] != w.fixture.Gate || result["vacuous"] != false {
			w.t.Fatalf("missing %s evidence: %v", key, ready)
		}
	}
	item := deputy.slice("delivery")
	if item["host_released"] != true || item["attempts_used"] != float64(0) || w.git(parent, "rev-parse", "HEAD") != w.base {
		w.t.Fatalf("job not released or parent advanced early: %v", item)
	}
	return tip
}

func TestBBXDelegation(t *testing.T) {
	var f workflowFixture
	readBaseline(t, "workflow", &f)
	if f.Baseline != originalBBX || len(f.Inline) != 1 {
		t.Fatal("missing workflow baseline")
	}
	w := newWorkflow(t, workflowCommands(t), f)
	parent := w.branch()
	opened, child := openDeputyCheckout(w)
	checkDeputyScope(w, opened, child)
	tip := checkDeputyDelivery(w, opened, parent, child)
	branch := opened["child_branch"].(string)
	merged := w.cli(0, "merge-branch", branch, tip)
	if merged["delegation_id"] != opened["delegation_id"] || merged["delegation_generation"] != opened["generation"] ||
		merged["instance_id"] != opened["child_instance_id"] || merged["parent_instance_id"] != opened["parent_instance_id"] ||
		merged["dest_ref"] != f.Target || merged["main_before"] != w.base || merged["main_after"] != tip || merged["verified_sha"] != tip ||
		!reflect.DeepEqual(merged["slice_dispositions"], object{"delivery": object{"direct": "engine_landed"}}) {
		t.Fatalf("merge does not cover the submitted slice: %v", merged)
	}
	if data, err := os.ReadFile(filepath.Join(parent, "result")); err != nil || string(data) != f.Result ||
		w.git(parent, "rev-parse", "HEAD") != tip || w.git(parent, "status", "--porcelain") != "" {
		t.Fatalf("parent checkout does not contain the verified result: %q %v", data, err)
	}
	// The default merge seals the delegation and keeps its registered checkout.
	registered := w.git(w.repo, "worktree", "list", "--porcelain", "-z")
	entry := "worktree " + child + "\x00HEAD " + tip + "\x00branch refs/heads/" + branch + "\x00"
	if !strings.Contains(registered, entry) || w.git(child, "status", "--porcelain") != "" {
		t.Fatalf("deputy checkout missing or changed after merge: %q", registered)
	}
	status := w.cli(0, "status", "--branch", f.Branch)
	rows, _ := status["branches"].([]any)
	if len(rows) != 1 || status["total_runs"] != float64(1) || status["total_merges"] != float64(1) {
		t.Fatalf("unexpected parent history: %v", status)
	}
	if rows[0].(object)["instance_id"] != opened["parent_instance_id"] {
		t.Fatalf("delivery changed the parent instance: %v", rows)
	}
	delegations, _ := rows[0].(object)["delegations"].([]any)
	if len(delegations) != 1 {
		t.Fatalf("lost delegation: %v", rows)
	}
	final := delegations[0].(object)
	if final["state"] != "ABSORBED" || final["delegation_id"] != opened["delegation_id"] || final["merged_oid"] != tip ||
		final["open_child_leases"] != float64(0) || final["unknown_child_leases"] != float64(0) {
		t.Fatalf("delegation still has outstanding work: %v", final)
	}
	w.assertPrimaryUnchanged()
}
