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

// These cases follow 34b70c13's test_snapshot_batch_handoff_rebase_and_gc,
// test_snapshot_blocked_slice_recovery_and_pre_tool_guard and
// test_context_subturns_and_local_verification_rework. The Go peer returns
// structured messages. Only the real host can turn those edits into commits.
const workerOutput = "worker-output-e031\n"

func workerReply(t *testing.T, state string) peerReply {
	t.Helper()
	edits, reads := []object{}, []object{}
	switch state {
	case "completed":
		edits = append(edits, object{"op": "create", "path": "result", "new": workerOutput, "old": nil, "from_path": nil, "start_line": nil, "end_line": nil})
	case "need_context":
		reads = append(reads, object{"path": "source.txt", "start_line": 1, "end_line": 1})
	case "blocked":
	default:
		t.Fatal("unexpected worker state", state)
	}
	return peerReply{Mode: "completed", Text: workflowJSON(t, object{"state": state, "summary": "fixture " + state, "assumptions": []string{}, "edits": edits, "reads": reads})}
}

func workerSetup(t *testing.T, replies ...peerReply) (*workflow, *poolRun) {
	t.Helper()
	var f workflowFixture
	readBaseline(t, "workflow", &f)
	if f.Baseline != originalBBX {
		t.Fatal("wrong worker fixture")
	}
	w := newWorkflow(t, workflowCommands(t), f)
	p := buildPool(t)
	workflowOK(t, os.Link(p.daemon, filepath.Join(filepath.Dir(w.bin), "bbx-pool-daemon")))
	w.env = append(w.env, "BBX_CONFIG_DIR="+p.config, "CODEX_BIN="+p.peer, "BBX_PROXY_HOST=127.0.0.1", "BBX_PROXY_PORT="+probePort(t))
	p.setPeerReplies(t, replies...)
	t.Cleanup(func() {
		if !t.Failed() {
			daemon := int(p.control(t, "status")["pid"].(float64))
			p.drainClient(t)
			waitForProcessExit(t, daemon)
		}
	})
	return w, p
}

func workerSubmission(w *workflow, id string) object {
	w.t.Helper()
	f := w.fixture
	slice := object{"slice_id": "direct", "intent": "Read source.txt as needed and create result", "scope": object{"allowed": []string{"result"}}, "verify_cmd": f.Gate}
	receipt := w.cli(0, "submit", "--branch", f.Branch, "--request-id", id, "--run-id", id, "--slices", workflowJSON(w.t, []object{slice}), "--model", "fixed", "--max-attempts", "2")
	tickets := receipt["tickets"].([]any)
	if len(tickets) != 1 || receipt["job_host_diag_warning"] != nil {
		w.t.Fatal(receipt)
	}
	ticket := tickets[0].(object)
	binding := ticket["binding"].(object)
	if ticket["request_id"] != id || ticket["state"] != "ACTIVE" || ticket["generation"] != float64(1) ||
		ticket["attempt_id"] == "" || binding["attempt_id"] != ticket["attempt_id"] || binding["lease_id"] != ticket["lease_id"] ||
		binding["turn_id"] != nil || binding["pool_instance_id"] != nil {
		w.t.Fatal(ticket)
	}
	return ticket
}

func checkWorkerDelivery(w *workflow, p *poolRun, child, commit string, item object) {
	w.t.Helper()
	if w.git(child, "rev-parse", "HEAD") != commit || w.git(w.repo, "rev-parse", w.fixture.Target) != commit || w.git(child, "status", "--porcelain") != "" {
		w.t.Fatal("candidate not published to a clean child checkout")
	}
	data, err := os.ReadFile(filepath.Join(child, "result"))
	workflowOK(w.t, err)
	if string(data) != workerOutput || w.git(w.repo, "diff", "--name-only", w.base, commit) != "result" ||
		w.git(w.repo, "rev-parse", commit+"^") != w.base {
		w.t.Fatal("wrong candidate edit")
	}
	path := item["wt_real"].(string)
	relative, err := filepath.Rel(w.root, path)
	if err != nil || !filepath.IsLocal(relative) || item["host_released"] != true {
		w.t.Fatal("unreleased worker checkout", path)
	}
	if _, err := os.Lstat(path); !os.IsNotExist(err) {
		w.t.Fatal("temporary worker checkout retained", err)
	}
	if gc := w.cli(0, "gc", "--apply"); w.git(child, "rev-parse", "HEAD") != commit || !noWorkerWarnings(gc) {
		w.t.Fatal("GC changed live branch or reported failure", gc)
	}
	if w.git(w.repo, "rev-parse", "HEAD") != w.base || w.git(w.repo, "status", "--porcelain") != "" || w.git(w.repo, "symbolic-ref", "HEAD") != w.fixture.Base {
		w.t.Fatal("worker changed main")
	}
	if !p.loadState() {
		w.t.Fatal("missing controlled pool")
	}
	status := p.control(w.t, "status")
	if status["active_turns"] != float64(0) || status["codex"] != p.peer {
		w.t.Fatal("pool ownership or slot", status)
	}
	calls, err := os.ReadFile(filepath.Join(p.root, "calls"))
	workflowOK(w.t, err)
	methods := string(calls)
	if strings.Count(methods, "thread/start\n") != 1 || strings.Count(methods, "thread/resume\n") != 1 ||
		strings.Count(methods, "turn/start\n") != 2 || strings.Count(methods, "thread/unsubscribe\n") != 2 {
		w.t.Fatal("missing or repeated worker calls", methods)
	}
}

func noWorkerWarnings(gc object) bool {
	warnings, _ := gc["warnings"].([]any)
	return len(warnings) == 0
}

func checkWorkerLedger(w *workflow, session, first, second string) {
	w.t.Helper()
	if strings.TrimSpace(session) == "" {
		w.t.Fatal("missing worker session")
	}
	var worker []object
	dir := filepath.Join(w.root, "home", "logs", "events")
	files, err := os.ReadDir(dir)
	workflowOK(w.t, err)
	seen := make(map[string]bool)
	for _, file := range files {
		if !file.Type().IsRegular() || !strings.HasSuffix(file.Name(), ".jsonl") {
			continue
		}
		raw, err := os.ReadFile(filepath.Join(dir, file.Name()))
		workflowOK(w.t, err)
		for _, line := range bytes.Split(bytes.TrimSpace(raw), []byte("\n")) {
			var ev object
			workflowOK(w.t, json.Unmarshal(line, &ev))
			if ev["component"] == "codex_runner" {
				key, _ := ev["event_id"].(string)
				if key == "" || seen[key] {
					w.t.Fatal("missing or duplicate worker event", key)
				}
				seen[key] = true
				worker = append(worker, ev)
			}
		}
	}
	if len(worker) != 4 || first == second || first == "" || second == "" {
		w.t.Fatal("expected two distinct, paired turn events", worker)
	}
	for i, id := range []string{first, second} {
		begin, end := worker[2*i], worker[2*i+1]
		if begin["action"] != "turn_preflight" || end["action"] != "turn_complete" || begin["correlation_id"] != id || end["correlation_id"] != id ||
			begin["idempotency_key"] != id+":reserve" || end["idempotency_key"] != id+":finish" || end["exit_code"] != float64(0) {
			w.t.Fatal("unmatched attempt", begin, end)
		}
		metrics := end["metrics"].(object)
		if !reflect.DeepEqual(metrics["started_attempt_ids"], []any{id}) || !reflect.DeepEqual(metrics["authorized_attempt_ids"], []any{id}) ||
			len(metrics["unknown_attempt_ids"].([]any)) != 0 || metrics["sandbox"] != "readonly" || metrics["session_id"] != session {
			w.t.Fatal("worker accounting", metrics)
		}
	}
}

func TestBBXWorkerJob(t *testing.T) {
	request, finish := workerReply(t, "need_context"), workerReply(t, "completed")
	request.Forbid = "worker-context-e031"
	finish.Require = "1: worker-context-e031"
	finish.Forbid = "line-not-requested"
	w, p := workerSetup(t, request, finish)
	workflowOK(t, os.WriteFile(filepath.Join(w.repo, "source.txt"), []byte("worker-context-e031\nline-not-requested\n"), 0644))
	w.git(w.repo, "add", "source.txt")
	w.git(w.repo, "commit", "-qm", "source")
	w.base = w.git(w.repo, "rev-parse", "HEAD")
	child := w.branch()
	ticket := workerSubmission(w, "with-context")
	lease := ticket["lease_id"].(string)
	receipt := w.wait(lease, 0)
	item := w.slice("with-context")
	round := item["rounds"].([]any)[0].(object)
	attempt := ticket["attempt_id"].(string)
	if item["attempts_used"] != float64(1) || round["context_rounds"] != float64(1) || !reflect.DeepEqual(round["attempt_states"], object{attempt: "started"}) || !reflect.DeepEqual(round["context_attempt_states"], object{attempt + ":ctx1": "started"}) {
		t.Fatal("unexpected charges", round)
	}
	wantPin := []any{object{"path": "source.txt", "blob_oid": w.git(w.repo, "rev-parse", w.base+":source.txt")}}
	firstTurn, _ := round["prior_turn_ids"].(object)[attempt].(string)
	lastTurn, _ := receipt["turn_id"].(string)
	session, _ := receipt["thread_id"].(string)
	turn := round["turn"].(object)
	if !reflect.DeepEqual(round["dynamic_read_pins"], wantPin) || firstTurn == "" || lastTurn == "" || firstTurn == lastTurn ||
		turn["turn_id"] != lastTurn || turn["session_id"] != session || item["session_id"] != session || turn["worker_state"] != "completed" {
		t.Fatal("incorrect read evidence", round)
	}
	if receipt["state"] != "ABSORBED" || receipt["lease_id"] != lease || receipt["attempt_id"] != attempt || receipt["candidate_oid"] != round["pinned_oid"] ||
		round["dispatch_kind"] != "worker" || round["clean"] != true || round["fence_ok"] != true || round["local_verify"].(object)["ok"] != true || round["join_verify"].(object)["ok"] != true {
		t.Fatal(receipt)
	}
	waitForProcessExit(t, int(receipt["job_pid"].(float64)))
	checkWorkerDelivery(w, p, child, receipt["landed_oid"].(string), item)
	checkWorkerLedger(w, session, attempt, attempt+":ctx1")
	t.Logf("job %s verified %s, read %s, absorbed %s", lease, round["pinned_oid"], wantPin[0].(object)["blob_oid"], receipt["landed_oid"])
}

func TestBBXWorkerRecovery(t *testing.T) {
	second := workerReply(t, "completed")
	second.Require = "fixture blocked"
	w, p := workerSetup(t, workerReply(t, "blocked"), second)
	child := w.branch()
	const id = "retry-worker"
	ticket := workerSubmission(w, id)
	lease := ticket["lease_id"].(string)
	blocked := w.wait(lease, 1)
	before := w.slice(id)
	if blocked["state"] != "ESCALATED" || blocked["lease_id"] != lease || before["attempts_used"] != float64(1) || w.git(child, "rev-parse", "HEAD") != w.base {
		t.Fatal("blocked worker consumed wrong budget", blocked, before)
	}
	first := before["rounds"].([]any)[0].(object)
	if first["turn"].(object)["worker_state"] != "blocked" || first["pinned_oid"] != nil || first["staged"] != false {
		t.Fatal("blocked worker published a candidate", first)
	}
	resumed := w.cli(0, "run", id, "direct", "--continue", "--auto-stage", "--expect-round", "1", "--max-attempts", "2", "--model", "fixed")
	if resumed["round_id"] != "r2" || resumed["dispatch_kind"] != "worker" || resumed["staged"] != true || resumed["staged_oid"] != resumed["pinned_oid"] || resumed["local_verify"].(object)["ok"] != true || w.git(child, "rev-parse", "HEAD") != w.base {
		t.Fatal("incorrect staging", resumed)
	}
	after := w.slice(id)
	session, _ := blocked["thread_id"].(string)
	if first["turn"].(object)["session_id"] != session || resumed["turn"].(object)["session_id"] != session || after["session_id"] != session {
		t.Fatal("recovery did not resume the blocked session")
	}
	if after["attempts_used"] != float64(2) || len(after["rounds"].([]any)) != 2 || !reflect.DeepEqual(after["rounds"].([]any)[0], first) {
		t.Fatal(after)
	}
	landed := w.cli(0, "land-batch", id, "--handoff")
	if landed["advanced"] != true || landed["partial"] != false || landed["mode"] != "handoff" ||
		landed["slice_heads"].(object)["direct"] != resumed["staged_oid"] || landed["current_tip"] != w.base {
		t.Fatal(landed)
	}
	waitForProcessExit(t, int(blocked["job_pid"].(float64)))
	checkWorkerDelivery(w, p, child, landed["landed_oid"].(string), after)
	checkWorkerLedger(w, session, ticket["attempt_id"].(string), resumed["budget"].(object)["attempt_id"].(string))
	t.Logf("recovered %s, staged %s, landed %s", lease, resumed["staged_oid"], landed["landed_oid"])
}
