package system_test

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"maps"
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"slices"
	"testing"
	"time"
)

// Only the transport is managed here. The bridge starts the real CLI, which
// starts the job host beside it. All edits are inline, with no model available.
type runtimeSession struct {
	t      *testing.T
	child  *exec.Cmd
	cancel context.CancelFunc
	input  io.WriteCloser
	output *bufio.Reader
	diag   bytes.Buffer
	id     int
}

func startRuntimeSession(w *workflow, bridge string) *runtimeSession {
	t := w.t
	t.Helper()
	ctx, cancel := context.WithTimeout(t.Context(), 3*workflowStepTimeout)
	t.Cleanup(cancel)
	cmd := exec.CommandContext(ctx, bridge)
	cmd.Dir = w.repo
	cmd.Env = append(slices.Clone(w.env), "BBX_RUNTIME_BIN="+w.bin)
	in, err := cmd.StdinPipe()
	workflowOK(t, err)
	out, err := cmd.StdoutPipe()
	workflowOK(t, err)
	s := &runtimeSession{t: t, child: cmd, cancel: cancel, input: in, output: bufio.NewReader(out)}
	cmd.Stderr = &s.diag
	workflowOK(t, cmd.Start())
	t.Cleanup(s.close)
	hello := s.request("initialize", object{"protocolVersion": "2025-03-26"})["result"].(object)
	info := hello["serverInfo"].(object)
	if hello["protocolVersion"] != "2025-03-26" || info["name"] != "bbx" || info["version"] != w.fixture.Version {
		t.Fatal("invalid runtime handshake", hello)
	}
	workflowOK(t, json.NewEncoder(s.input).Encode(object{"jsonrpc": "2.0", "method": "notifications/initialized"}))
	return s
}

func (s *runtimeSession) close() {
	s.t.Helper()
	if s.child.ProcessState != nil {
		return
	}
	err := s.input.Close()
	extra, readErr := io.ReadAll(s.output)
	waitErr := s.child.Wait()
	s.cancel()
	if err != nil || readErr != nil || waitErr != nil || len(extra) > 0 || s.diag.Len() != 0 {
		s.t.Errorf("bridge close: %v, %v, %v, extra=%q, stderr=%q", err, readErr, waitErr, extra, &s.diag)
	}
}

func (s *runtimeSession) request(method string, params object) object {
	t := s.t
	t.Helper()
	s.id++
	workflowOK(t, json.NewEncoder(s.input).Encode(object{"jsonrpc": "2.0", "id": s.id, "method": method, "params": params}))
	reply, ok := receiveRPC(t, s.output).(object)
	_, valid := reply["result"].(object)
	if !ok || !valid || reply["jsonrpc"] != "2.0" || reply["id"] != float64(s.id) || reply["error"] != nil {
		t.Fatalf("%s response for id %d: %v", method, s.id, reply)
	}
	return reply
}

func (s *runtimeSession) call(name string, args object, success bool) object {
	s.t.Helper()
	frame := s.request("tools/call", object{"name": "bbx_" + name, "arguments": args})
	response := frame["result"].(object)
	text, _ := toolContent(s.t, frame)["text"].(string)
	var receipt object
	if json.Unmarshal([]byte(text), &receipt) != nil || response["isError"] != !success || receipt["ok"] != success {
		s.t.Fatalf("%s outer and inner verdicts must agree (expected success=%t): %.1800v", name, success, response)
	}
	return receipt
}

// The job host starts in its own session. Bridge shutdown cannot reap it.
// Register this cleanup before submitting, including the interval before the
// test learns the verifier PID from its rendezvous file.
type pendingMCPJob struct {
	session  *runtimeSession
	gate     verificationGate
	release  func()
	id       string
	waited   bool
	verifier heldVerifier
}

func holdMCPJob(s *runtimeSession, g verificationGate, id string) *pendingMCPJob {
	return &pendingMCPJob{session: s, gate: g, release: g.arm(), id: id}
}

func (j *pendingMCPJob) ready() heldVerifier {
	j.waited = true
	j.verifier = j.gate.ready(j.id)
	return j.verifier
}

func (j *pendingMCPJob) finish() {
	w := j.gate.w
	t := w.t
	t.Helper()
	var host int
	// Do not let a missing or malformed status/marker strand the gate.
	defer func() {
		j.release()
		if host > 1 {
			defer waitForProcessExit(t, host)
		}
		if j.verifier.pid > 1 {
			waitForProcessExit(t, j.verifier.pid)
		}
	}()
	j.session.close()
	if j.verifier.pid > 1 {
		host = j.verifier.parent
		return
	}

	// No acknowledgement was required to reach this path. Consult the
	// public registration before assuming a child was ever created.
	status := w.cli(0, "status")
	runs, ok := status["runs"].([]any)
	if !ok {
		t.Error("no public run list for cleanup")
		return
	}
	for _, item := range runs {
		if item.(object)["run_id"] != j.id {
			continue
		}
		run := w.cli(0, "status", j.id)["run"].(object)
		pid, _ := run["camp_pid"].(float64)
		if pid <= 1 {
			t.Error("registered job has no host identity for cleanup")
			return
		}
		host = int(pid)
		if !j.waited {
			// Observe at most once, even if the first readiness check failed.
			if v := j.ready(); v.parent != host {
				t.Fatalf("verifier parent %d, registered host %d", v.parent, host)
			}
		}
		return
	}
}

func testEarlyMCPDisconnect(t *testing.T, cli, bridge string, f workflowFixture) {
	w := newWorkflow(t, cli, f)
	child := w.branch()
	g := newVerificationGate(w)
	job := g.stage(concurrentExample{ID: "early", Branch: f.Branch, Spec: f.Inline[0]})
	first := startRuntimeSession(w, bridge)
	held := holdMCPJob(first, g, job.ID)
	original := errors.New("leave before observing verifier")
	err := func() error {
		defer held.finish()
		first.call("submit", object{"repo": w.repo, "branch": f.Branch, "request_id": job.ID, "run_id": job.ID, "slices": []object{job.Spec}}, true)
		return original
	}()
	v := held.verifier
	if err != original || first.child.ProcessState == nil || !first.child.ProcessState.Success() || v.pid <= 1 || v.parent <= 1 {
		t.Fatalf("premature return lost shutdown evidence: %v, verifier=%+v", err, v)
	}
	if w.git(child, "rev-parse", "HEAD") != w.base || w.git(child, "status", "--porcelain") != "" {
		t.Fatal("unclaimed work reached the branch")
	}
	w.assertPrimaryUnchanged()
	t.Logf("early disconnect: bridge=%d job=%d verifier=%d all exited", first.child.Process.Pid, v.parent, v.pid)
}

// The fixed workflow comes from 34b70c13, test_assembly_batch_smoke.py
// (inline delivery) and test_assembly_mcp_snapshot.py (status projection).
// The verifier pauses only to establish process identity across a reconnect.
func TestBBXMCPRuntime(t *testing.T) {
	var f workflowFixture
	readBaseline(t, "workflow", &f)
	if f.Baseline != originalBBX || len(f.Inline) != 1 || len(f.Denied) != 1 || len(f.History) == 0 {
		t.Fatal("missing frozen workflow")
	}
	edits, ok := f.Inline[0]["edits"].([]any)
	if !ok || len(edits) != 1 || edits[0].(object)["op"] != "create" || edits[0].(object)["new"] != f.Result {
		t.Fatal("expected a fixed inline edit")
	}
	cli := workflowCommands(t)
	bridge := filepath.Join(filepath.Dir(cli), "bbx-mcp")
	compileBBX(t, bridge, "./assembly/cmd/bbx-mcp")
	// Pin the release contract. No status probe or model capability is needed.
	meta := filepath.Join(filepath.Dir(filepath.Dir(cli)), "contracts", "cli")
	workflowOK(t, os.MkdirAll(meta, 0700))
	workflowOK(t, os.WriteFile(filepath.Join(meta, "contract.json"), []byte(workflowJSON(t, object{"contract_version": f.Version, "bridge_handover": true})), 0600))
	t.Run("early_disconnect", func(t *testing.T) { testEarlyMCPDisconnect(t, cli, bridge, f) })
	w := newWorkflow(t, cli, f)
	first := startRuntimeSession(w, bridge)
	defer first.close()
	branch := first.call("branch", object{"repo": w.repo, "branch": f.Branch, "goal": f.Goal, "gate": f.Gate, "protect": []string{f.Protected}}, true)
	child, _ := branch["child_wt"].(string)
	instance, _ := branch["instance_id"].(string)
	contract, _ := branch["contract"].(object)
	if instance == "" || branch["branch"] != f.Branch || branch["target_ref"] != f.Target || contract["goal"] != f.Goal || contract["gate"] != f.Gate || branch["contract_version"] != float64(f.InitialVersion) {
		t.Fatal("branch mismatch", branch)
	}
	physical, err := filepath.EvalSymlinks(child)
	workflowOK(t, err)
	rel, err := filepath.Rel(w.root, physical)
	workflowOK(t, err)
	if !filepath.IsLocal(rel) || physical == w.repo || w.git(physical, "rev-parse", "HEAD") != w.base {
		t.Fatal("unexpected worktree", child)
	}
	active := first.call("status", object{"repo": w.repo, "branch": f.Branch}, true)
	branches := active["branches"].([]any)
	if active["contract_version"] != f.Version || len(branches) != 1 || branches[0].(object)["instance_id"] != instance {
		t.Fatal("stale branch", active)
	}
	for _, key := range f.History {
		if _, ok := active[key]; ok {
			t.Fatal("implicit history", key)
		}
	}

	// The original batch protection case uses the CLI's nested form. MCP
	// exposes those same fields directly on the slice.
	bad := f.Denied[0]
	move := maps.Clone(bad["spec"].(object))
	move["slice_id"] = bad["slice_id"]
	denial := first.call("submit", object{"repo": w.repo, "branch": f.Branch, "request_id": "move", "protect": []string{f.Protected}, "slices": []object{move}}, false)
	if denial["code"] != "HOST_PATH_DISALLOWED" || denial["exit_code"] != float64(2) || w.cli(0, "status")["total_runs"] != float64(0) {
		t.Fatal("protected edit reached dispatch", denial)
	}

	g := newVerificationGate(w)
	job := g.stage(concurrentExample{ID: "direct", Branch: f.Branch, Spec: f.Inline[0]})
	args := object{"repo": w.repo, "branch": f.Branch, "request_id": job.ID, "run_id": job.ID, "slices": []object{job.Spec}}
	pending := holdMCPJob(first, g, job.ID)
	defer pending.finish()
	submitted := first.call("submit", args, true)
	first.close()
	verifier := pending.ready()
	tickets := submitted["tickets"].([]any)
	if submitted["run_id"] != job.ID || submitted["request_id"] != job.ID || len(tickets) != 1 {
		t.Fatal("ticket envelope", submitted)
	}
	ticket := tickets[0].(object)
	lease, _ := ticket["lease_id"].(string)
	want := object{"lease_id": lease, "slice_id": job.Spec["slice_id"], "branch": f.Branch, "instance_id": instance, "state": "ACTIVE"}
	if lease == "" || !reflect.DeepEqual(ticket, want) {
		t.Fatal("public ticket projection", ticket, want)
	}
	run := w.cli(0, "status", job.ID)["run"].(object)
	live := run["slices"].(object)["direct"].(object)["lease"].(object)
	if live["lease_id"] != lease || live["state"] != "ACTIVE" || live["job_pid"] != float64(verifier.parent) || run["camp_pid"] != live["job_pid"] {
		t.Fatal("lost host on disconnect", live, verifier)
	}

	second := startRuntimeSession(w, bridge)
	defer second.close()
	changed := maps.Clone(args)
	changed["slices"] = f.Inline
	if conflict := second.call("submit", changed, false); conflict["code"] != "REQUEST_CONFLICT" || conflict["exit_code"] != float64(1) {
		t.Fatal("request identity reused for a different command", conflict)
	}
	replay := second.call("submit", args, true)
	if !reflect.DeepEqual(replay["tickets"], tickets) {
		t.Fatal("replay issued a different ticket", replay)
	}
	if replayed := w.cli(0, "status", job.ID)["run"].(object); replayed["camp_pid"] != run["camp_pid"] {
		t.Fatal("replay replaced the detached host", replayed)
	}
	pending.release()

	row := second.call("wait", object{"repo": w.repo, "branch": f.Branch, "lease_ids": []string{lease}, "timeout_sec": int(workflowJobTimeout / time.Second)}, true)
	if row["lease_id"] != lease || row["run_id"] != job.ID || row["slice_id"] != job.Spec["slice_id"] || row["state"] != "ABSORBED" {
		t.Fatal("wrong delivered ticket", row)
	}
	for _, key := range []string{"local_verify", "join_verify", "verify"} {
		if _, leaked := row[key]; leaked {
			t.Fatal("leaked private verification", row)
		}
	}
	full := w.cli(0, "status")
	history := second.call("status", object{"repo": w.repo, "history": true}, true)
	if full["total_runs"] != float64(1) {
		t.Fatal("wrong registrations", full)
	}
	for _, key := range f.History {
		if key == "runs" {
			continue
		}
		actual, ok := history[key]
		if !ok || !reflect.DeepEqual(actual, full[key]) {
			t.Fatalf("CLI/MCP history mismatch %s: %v vs %v", key, full[key], actual)
		}
	}
	// Public encode_cli_receipt drops the null merged_verified_sha. Assert
	// the complete projected row, independently tying its OID to real Git.
	expectedRun := object{"run_id": job.ID, "target_ref": f.Target, "branch": f.Branch, "child_wt": child, "base_sha": w.base,
		"goal": f.Goal, "state": "landed", "planned_slices": []any{job.Spec["slice_id"]}, "total_slices": float64(1),
		"ready_slices": float64(1), "staged_slices": float64(0), "landed_oid": w.git(physical, "rev-parse", "HEAD")}
	if !reflect.DeepEqual(history["runs"], []any{expectedRun}) {
		t.Fatalf("public history: %v, want %v", history["runs"], expectedRun)
	}
	expectedRun["merged_verified_sha"] = nil
	if !reflect.DeepEqual(full["runs"], []any{expectedRun}) {
		t.Fatalf("CLI history: %v, want %v", full["runs"], expectedRun)
	}
	item := w.slice(job.ID)
	rounds := item["rounds"].([]any)
	if len(rounds) != 1 || item["attempts_used"] != float64(0) || rounds[0].(object)["local_verify"].(object)["ok"] != true || rounds[0].(object)["join_verify"].(object)["ok"] != true {
		t.Fatal("wrong round or budget", item)
	}
	scratch, _ := item["wt_real"].(string)
	relative, relErr := filepath.Rel(w.root, scratch)
	if relErr != nil || !filepath.IsLocal(relative) {
		t.Fatalf("invalid inline checkout %q: %v", scratch, relErr)
	}
	if _, err := os.Stat(scratch); !os.IsNotExist(err) {
		t.Fatalf("inline checkout was not retired: %v", err)
	}
	contents, err := os.ReadFile(filepath.Join(physical, "result"))
	workflowOK(t, err)
	if string(contents) != f.Result || w.git(physical, "status", "--porcelain") != "" || w.git(physical, "rev-parse", "HEAD") == w.base {
		t.Fatal("wrong child result", string(contents))
	}
	second.close()
	w.assertPrimaryUnchanged()
	t.Logf("branch=%s instance=%s lease=%s run=%s jobPID=%d state=%s commit=%s", f.Branch, instance, lease, job.ID, verifier.parent, row["state"], expectedRun["landed_oid"])
}
