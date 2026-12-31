package system_test

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"maps"
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"slices"
	"testing"
	"time"
)

type concurrentExample struct {
	ID, Branch, File, Content string
	Spec, Ticket              object
}

func concurrencyExamples(t *testing.T) (workflowFixture, []concurrentExample) {
	t.Helper()
	var ordinary workflowFixture
	readBaseline(t, "workflow", &ordinary)
	var samples struct {
		Baseline, Conflict string
		Cases              []concurrentExample
	}
	readBaseline(t, "occ_concurrency", &samples)
	if ordinary.Baseline != originalBBX || samples.Baseline != originalBBX || len(samples.Cases) != 4 || samples.Conflict != samples.Cases[0].File {
		t.Fatal("wrong concurrency reference")
	}
	ordinary.Gate = "true"
	return ordinary, samples.Cases
}

func (c concurrentExample) checkout(w *workflow) string {
	branch := *w
	branch.fixture.Branch = c.Branch
	branch.fixture.Target = "refs/heads/" + c.Branch
	return branch.branch()
}

func (c concurrentExample) submitArgs(t *testing.T) []string {
	return []string{"--branch", c.Branch, "--request-id", c.ID, "--run-id", c.ID, "--slices", workflowJSON(t, []object{c.Spec})}
}

func (c concurrentExample) verifyWith(cmd string) concurrentExample {
	c.Spec = maps.Clone(c.Spec)
	c.Spec["verify_cmd"] = cmd
	return c
}

// Start every overlapping process before waiting for its result. The test
// goroutine checks the exit code and parses stdout only after Wait returns.
type concurrentCall struct {
	cmd       *exec.Cmd
	out, diag bytes.Buffer
	waited    bool
}

func startCLI(w *workflow, command string, args ...string) *concurrentCall {
	t := w.t
	t.Helper()
	ctx, cancel := context.WithTimeout(t.Context(), workflowStepTimeout)
	call := &concurrentCall{cmd: exec.CommandContext(ctx, w.bin, append([]string{command, w.repo}, args...)...)}
	call.cmd.Dir = w.repo
	call.cmd.Env = append(slices.Clone(w.env), "BBX_OUTPUT_PROFILE=cli")
	call.cmd.Stdout, call.cmd.Stderr = &call.out, &call.diag
	if err := call.cmd.Start(); err != nil {
		cancel()
		t.Fatal(err)
	}
	t.Cleanup(func() {
		cancel()
		if !call.waited {
			_ = call.cmd.Wait()
		}
	})
	return call
}

func (c *concurrentCall) receipt(t *testing.T, exit int) object {
	t.Helper()
	err := c.cmd.Wait()
	c.waited = true
	var got object
	if c.cmd.ProcessState == nil || c.cmd.ProcessState.ExitCode() != exit || json.Unmarshal(c.out.Bytes(), &got) != nil || got["ok"] != (exit == 0) {
		t.Fatalf("bbx %s expected exit %d, got %v: %s %s", c.cmd.Args[1], exit, err, &c.out, &c.diag)
	}
	return got
}

func (c concurrentExample) ticket(t *testing.T, receipt object) string {
	t.Helper()
	rows, ok := receipt["tickets"].([]any)
	if !ok || len(rows) != 1 || receipt["request_id"] != c.ID || receipt["run_id"] != c.ID {
		t.Fatalf("%s: bad receipt %v", c.ID, receipt)
	}
	got := rows[0].(object)
	want := maps.Clone(c.Ticket)
	binding := maps.Clone(want["binding"].(object))
	want["binding"] = binding
	for _, key := range []string{"lease_id", "attempt_id", "instance_id"} {
		value, _ := got[key].(string)
		if value == "" {
			t.Fatalf("%s: missing %s", c.ID, key)
		}
		want[key], binding[key] = value, value
	}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("ticket %v, expected %v", got, want)
	}
	return got["lease_id"].(string)
}

func (c concurrentExample) awaitSubmitted(w *workflow, lease string) {
	deadline := time.Now().Add(workflowJobTimeout)
	for {
		slice := w.slice(c.ID)
		row, ok := slice["lease"].(object)
		if !ok || row["lease_id"] != lease {
			w.t.Fatalf("lost ticket %s: %v", lease, slice)
		}
		if row["state"] == "SUBMITTED" {
			rounds := slice["rounds"].([]any)
			if len(rounds) != 1 || rounds[0].(object)["local_verify"].(object)["ok"] != true {
				w.t.Fatal("replayed or unverified candidate", slice)
			}
			return
		}
		if row["state"] != "ACTIVE" || time.Now().After(deadline) {
			w.t.Fatalf("expected submitted ticket %s: %v", lease, slice)
		}
		time.Sleep(workflowStatusPoll)
	}
}

func (c concurrentExample) beginWait(w *workflow, lease string) *concurrentCall {
	return startCLI(w, "wait", "--branch", c.Branch, "--lease-ids", lease, "--timeout-sec", fmt.Sprint(int(workflowJobTimeout.Seconds())))
}

func (c concurrentExample) delivered(w *workflow, dir, lease string, row object) {
	t := w.t
	t.Helper()
	if row["state"] != "ABSORBED" || row["lease_id"] != lease || row["run_id"] != c.ID {
		t.Fatal("wrong delivery", row)
	}
	data, err := os.ReadFile(filepath.Join(dir, c.File))
	workflowOK(t, err)
	if string(data) != c.Content || w.git(dir, "status", "--porcelain") != "" {
		t.Fatalf("%s: got %q, expected %q", dir, data, c.Content)
	}
}

func testConcurrentDelivery(w *workflow, examples []concurrentExample) {
	t := w.t
	a, b := examples[0], examples[1]
	left, right := a.checkout(w), b.checkout(w)
	if left == right || a.File != b.File || a.Content == b.Content {
		t.Fatal("expected independent checkouts and colliding relative paths")
	}
	first := startCLI(w, "submit", a.submitArgs(t)...)
	duplicate := startCLI(w, "submit", a.submitArgs(t)...)
	other := startCLI(w, "submit", b.submitArgs(t)...)
	l, r := first.receipt(t, 0), duplicate.receipt(t, 0)
	leaseA := a.ticket(t, l)
	leaseB := b.ticket(t, other.receipt(t, 0))
	if l["replayed"] == r["replayed"] || !reflect.DeepEqual(l["tickets"], r["tickets"]) || leaseA == leaseB {
		t.Fatalf("expected one launch per request, got %v %v", l, r)
	}
	conflict := a.verifyWith("git status --porcelain")
	if got := w.cli(1, "submit", conflict.submitArgs(t)...); got["code"] != "REQUEST_CONFLICT" {
		t.Fatal(got)
	}
	a.awaitSubmitted(w, leaseA)
	b.awaitSubmitted(w, leaseB)
	lw, rw := a.beginWait(w, leaseA), b.beginWait(w, leaseB)
	a.delivered(w, left, leaseA, lw.receipt(t, 0))
	b.delivered(w, right, leaseB, rw.receipt(t, 0))
	for _, entry := range []struct {
		dir     string
		example concurrentExample
	}{{left, a}, {right, b}} {
		if w.git(entry.dir, "rev-list", "--count", w.base+"..HEAD") != "1" || len(w.slice(entry.example.ID)["rounds"].([]any)) != 1 {
			t.Fatal("replayed request appended work", entry.example.ID)
		}
	}
	w.assertPrimaryUnchanged()
}

func testAbortBeforeAbsorption(w *workflow, cases []concurrentExample) {
	t := w.t
	example := cases[0]
	child := example.checkout(w)
	lease := example.ticket(t, w.cli(0, "submit", example.submitArgs(t)...))
	example.awaitSubmitted(w, lease)
	other := example
	other.ID = "contender"
	if got := w.cli(1, "submit", other.submitArgs(t)...); got["code"] != "SCOPE_CONFLICT" {
		t.Fatal("lost reservation", got)
	}
	for range 2 {
		result := w.cli(0, "abort", "--branch", example.Branch, "--lease-id", lease, "--reason", "withdraw")
		if result["state"] != "ABORTED" || result["lease_id"] != lease || result["detail"] != "withdraw" {
			t.Fatal(result)
		}
	}
	if w.git(child, "rev-parse", "HEAD") != w.base || w.git(child, "status", "--porcelain") != "" {
		t.Fatal("cancelled candidate escaped")
	}
	replay := w.cli(0, "submit", example.submitArgs(t)...)
	if replay["replayed"] != true || example.ticket(t, replay) != lease || w.slice(example.ID)["lease"].(object)["state"] != "ABORTED" {
		t.Fatal("replay restarted cancelled work", replay)
	}
	replacement := w.cli(0, "submit", other.submitArgs(t)...)
	ticket := replacement["tickets"].([]any)[0].(object)["lease_id"].(string)
	if ticket == "" || ticket == lease {
		t.Fatal("reservation not reissued", replacement)
	}
	other.delivered(w, child, ticket, other.beginWait(w, ticket).receipt(t, 0))
	w.assertPrimaryUnchanged()
}

func TestBBXConcurrency(t *testing.T) {
	f, cases := concurrencyExamples(t)
	bin := workflowCommands(t)
	for _, tc := range []struct {
		name string
		run  func(*workflow, []concurrentExample)
	}{
		{"separate_branches_and_replay", testConcurrentDelivery},
		{"abort_before_absorption", testAbortBeforeAbsorption},
		{"tip_changed_during_wait", testTipChangedDuringWait},
		{"interrupted_inline_host", testInterruptedCamp},
	} {
		t.Run(tc.name, func(t *testing.T) { tc.run(newWorkflow(t, bin, f), cases) })
	}
}
