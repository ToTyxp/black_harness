package system_test

import (
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync"
	"syscall"
	"testing"
	"time"
)

const verifierSource = `package main

import (
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"syscall"
	"time"
)

// This verifier receives only its case ID and time budget. A ready marker
// identifies its own process and Unix session, never an inferred host PID.
func main() {
	bin, err := os.Executable()
	if err != nil || len(os.Args) != 4 {
		os.Exit(2)
	}
	dir := filepath.Dir(bin)
	marker := filepath.Join(dir, "armed")
	f, err := os.Open(marker)
	if errors.Is(err, os.ErrNotExist) {
		return
	}
	if err != nil {
		os.Exit(2)
	}
	defer f.Close()
	if err := syscall.Flock(int(f.Fd()), syscall.LOCK_SH); err != nil {
		os.Exit(2)
	}
	// An opener delayed until after cleanup must not join a retired gate.
	if _, err := os.Stat(marker); errors.Is(err, os.ErrNotExist) {
		return
	}
	timeout, err := time.ParseDuration(os.Args[2])
	if err != nil {
		os.Exit(2)
	}
	poll, err := time.ParseDuration(os.Args[3])
	if err != nil {
		os.Exit(2)
	}
	sid, err := syscall.Getsid(0)
	if err != nil {
		os.Exit(2)
	}
	tag := fmt.Sprintf("%s-%d-%d-%d", os.Args[1], os.Getpid(), os.Getppid(), sid)
	if err := os.WriteFile(filepath.Join(dir, "ready-"+tag), nil, 0600); err != nil {
		os.Exit(2)
	}
	until := time.Now().Add(timeout)
	for time.Now().Before(until) {
		if _, err := os.Stat(marker); errors.Is(err, os.ErrNotExist) {
			return
		}
		time.Sleep(poll)
	}
	os.Exit(1)
}`

type heldVerifier struct{ pid, parent, session int }

type verificationGate struct {
	w   *workflow
	dir string
}

func newVerificationGate(w *workflow) verificationGate {
	t := w.t
	t.Helper()
	dir := filepath.Join(w.root, "tools")
	source := filepath.Join(w.root, "verify.go")
	workflowOK(t, os.WriteFile(source, []byte(verifierSource), 0600))
	compileBBX(t, filepath.Join(dir, "occ-verifier"), source)
	return verificationGate{w, dir}
}

func (g verificationGate) stage(c concurrentExample) concurrentExample {
	return c.verifyWith(fmt.Sprintf("occ-verifier %s %s %s", c.ID, workflowStepTimeout, workflowStatusPoll))
}

// Defer release in the test body so it runs before CLI cancellation and
// directory cleanup, even if a readiness assertion terminates the test.
// The exclusive lock joins all verifiers, including unobserved ready markers.
// A terminated verifier also gives up its shared lock in the kernel.
func (g verificationGate) arm() func() {
	t := g.w.t
	t.Helper()
	path := filepath.Join(g.dir, "armed")
	gate, err := os.OpenFile(path, os.O_CREATE|os.O_EXCL|os.O_RDWR, 0600)
	workflowOK(t, err)
	return sync.OnceFunc(func() {
		defer gate.Close()
		if err := os.Remove(path); err != nil && !errors.Is(err, os.ErrNotExist) {
			t.Error(err)
		}
		if err := syscall.Flock(int(gate.Fd()), syscall.LOCK_EX); err != nil {
			t.Error(err)
		}
	})
}

func (g verificationGate) ready(id string) heldVerifier {
	t := g.w.t
	t.Helper()
	deadline := time.Now().Add(workflowJobTimeout)
	prefix := "ready-" + id + "-"
	for {
		entries, err := os.ReadDir(g.dir)
		workflowOK(t, err)
		for _, entry := range entries {
			if tag, ok := strings.CutPrefix(entry.Name(), prefix); ok {
				var v heldVerifier
				if n, err := fmt.Sscanf(tag, "%d-%d-%d", &v.pid, &v.parent, &v.session); err != nil || n != 3 || v.pid <= 1 || v.parent <= 1 || v.session <= 1 {
					t.Fatalf("invalid verifier identity %q", tag)
				}
				return v
			}
		}
		if time.Now().After(deadline) {
			t.Fatalf("no verifier rendezvous for %s", id)
		}
		time.Sleep(workflowStatusPoll)
	}
}

// Concurrent waits cannot overwrite an independent commit that moved the
// branch between verification and publication.
func testTipChangedDuringWait(w *workflow, cases []concurrentExample) {
	t := w.t
	g := newVerificationGate(w)
	a, b := g.stage(cases[2]), g.stage(cases[3])
	child := a.checkout(w)
	first := a.ticket(t, w.cli(0, "submit", a.submitArgs(t)...))
	second := b.ticket(t, w.cli(0, "submit", b.submitArgs(t)...))
	a.awaitSubmitted(w, first)
	b.awaitSubmitted(w, second)
	release := g.arm()
	defer release()
	x, y := a.beginWait(w, first), b.beginWait(w, second)
	g.ready(a.ID)
	g.ready(b.ID)
	peer := filepath.Join(child, "peer")
	workflowOK(t, os.WriteFile(peer, []byte("keep\n"), 0600))
	w.git(child, "add", "peer")
	w.git(child, "commit", "-qm", "test(branch):记录并发交付")
	tip := w.git(child, "rev-parse", "HEAD")
	release()
	for _, wait := range []*concurrentCall{x, y} {
		got := wait.receipt(t, 1)
		if got["code"] != "BRANCH_CAS_FAILED" {
			t.Fatal("stale candidate admitted", got)
		}
	}
	if w.git(child, "rev-parse", "HEAD") != tip || w.git(child, "status", "--porcelain") != "" {
		t.Fatal("peer tip overwritten")
	}
	// These new waits exercise recovery after the observed, asserted refusals.
	a.delivered(w, child, first, a.beginWait(w, first).receipt(t, 0))
	b.delivered(w, child, second, b.beginWait(w, second).receipt(t, 0))
	body, err := os.ReadFile(peer)
	workflowOK(t, err)
	if string(body) != "keep\n" || w.git(child, "merge-base", "HEAD", tip) != tip {
		t.Fatal("peer not preserved")
	}
	w.assertPrimaryUnchanged()
}

func waitForProcessExit(t *testing.T, pid int) {
	t.Helper()
	deadline := time.Now().Add(workflowJobTimeout)
	for {
		err := syscall.Kill(pid, 0)
		if errors.Is(err, syscall.ESRCH) {
			return
		}
		if err != nil || time.Now().After(deadline) {
			t.Fatalf("fixture process %d not stopped: %v", pid, err)
		}
		time.Sleep(workflowStatusPoll)
	}
}

// The verifier and job host start separate sessions. Require the verifier's
// direct parent and the live camp and ticket IDs to agree before signalling.
func interruptFixtureHost(w *workflow, c concurrentExample, lease string, v heldVerifier) {
	t := w.t
	t.Helper()
	run := w.cli(0, "status", c.ID)["run"].(object)
	item := run["slices"].(object)["direct"].(object)
	ticket := item["lease"].(object)
	pid, ok := ticket["job_pid"].(float64)
	self, err := syscall.Getsid(0)
	workflowOK(t, err)
	live, err := syscall.Getsid(v.pid)
	workflowOK(t, err)
	leader, err := syscall.Getsid(v.parent)
	workflowOK(t, err)
	if !ok || pid != float64(v.parent) || run["camp_pid"] != pid || ticket["lease_id"] != lease ||
		ticket["state"] != "ACTIVE" || leader == self || v.session != live || leader != v.parent || v.session != v.pid {
		t.Fatalf("host attribution failure: lease %s state %v pid %v camp %v verifier %+v, leader %d", lease, ticket["state"], pid, run["camp_pid"], v, leader)
	}
	workflowOK(t, syscall.Kill(v.parent, syscall.SIGKILL))
	waitForProcessExit(t, v.parent)
}

func testInterruptedCamp(w *workflow, cases []concurrentExample) {
	t := w.t
	g := newVerificationGate(w)
	c := g.stage(cases[0])
	child := c.checkout(w)
	release := g.arm()
	defer release()
	lease := c.ticket(t, w.cli(0, "submit", c.submitArgs(t)...))
	v := g.ready(c.ID)
	interruptFixtureHost(w, c, lease, v)
	release()
	waitForProcessExit(t, v.pid)
	lost := c.beginWait(w, lease).receipt(t, 1)
	if lost["state"] != "UNKNOWN" || lost["detail"] != "JOB_HOST_LOST" || lost["lease_id"] != lease {
		t.Fatal("unconfirmed stop released the ticket", lost)
	}
	other := c
	other.ID = "replacement"
	if got := w.cli(1, "submit", other.submitArgs(t)...); got["code"] != "SCOPE_CONFLICT" {
		t.Fatal("unknown lease admitted a peer", got)
	}
	row := w.cli(0, "abort", "--branch", c.Branch, "--lease-id", lease, "--reason", "host lost")
	if row["state"] != "ABORTED" || row["lease_id"] != lease {
		t.Fatal("dead inline host was not settled", row)
	}
	if w.git(child, "rev-parse", "HEAD") != w.base || w.git(child, "status", "--porcelain") != "" {
		t.Fatal("interrupted host published a candidate")
	}
	w.assertPrimaryUnchanged()
}

// Exercise the same deferred cleanup as an assertion failure with two real
// verifiers still blocked. The original error must survive and the old inode
// must have no shared holders before workflowTree can remove the directory.
func TestBBXVerifierEarlyExit(t *testing.T) {
	w := &workflow{t: t, root: workflowTree(t)}
	workflowOK(t, os.Mkdir(filepath.Join(w.root, "tools"), 0700))
	g := newVerificationGate(w)
	var probe *os.File
	var children []*exec.Cmd
	stop := errors.New("stop before publication")
	err := func() error {
		release := g.arm()
		defer release()
		file, err := os.Open(filepath.Join(g.dir, "armed"))
		workflowOK(t, err)
		probe = file
		t.Cleanup(func() { workflowOK(t, file.Close()) })
		for _, id := range []string{"first", "second"} {
			child := exec.Command(filepath.Join(g.dir, "occ-verifier"), id, workflowStepTimeout.String(), workflowStatusPoll.String())
			child.Dir = w.root
			child.Env = isolatedProcess(w.root)
			workflowOK(t, child.Start())
			t.Cleanup(func() {
				if child.ProcessState == nil {
					workflowOK(t, child.Wait())
				}
			})
			children = append(children, child)
			g.ready(id)
		}
		if err := syscall.Flock(int(probe.Fd()), syscall.LOCK_EX|syscall.LOCK_NB); !errors.Is(err, syscall.EWOULDBLOCK) {
			t.Fatalf("verifiers did not hold the gate: %v", err)
		}
		return stop
	}()
	if err != stop {
		t.Fatalf("original failure lost: %v", err)
	}
	workflowOK(t, syscall.Flock(int(probe.Fd()), syscall.LOCK_EX|syscall.LOCK_NB))
	for _, child := range children {
		workflowOK(t, child.Wait())
	}
}
