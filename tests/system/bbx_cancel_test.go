package system_test

import (
	"bytes"
	"context"
	"encoding/json"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"syscall"
	"testing"
	"time"
)

const cancelBranch = "feat/cancel"

// BatchInit is the public operation that creates a runnable slice without
// also starting a job. The actual worker is launched by the CLI under test.
const initCancelBatch = `package main
import("os";"bbx-go/assembly/container";"bbx-go/contracts/ports/worktree")
func main(){
 rt,err:=container.BuildRuntime(container.RuntimeOptions{})
 if err!=nil{panic(err)}
 id:="cancel"
 _,err=rt.OCC.BatchInit(os.Args[1],worktree.BatchInitOptions{
  Branch:os.Args[2],Goal:"signal test",RunID:&id,
  Slices:[]map[string]any{{"slice_id":"one","intent":"hold","verify_cmd":"git status --porcelain","scope":map[string]any{"allowed":[]any{"result"}}}},
 })
 if err!=nil{panic(err)}
}`

type cancelCase struct {
	*poolRun
	cli, repo, child, base string
	env                    []string
	jobPID                 int
}

func newCancelCase(t *testing.T, mode string) *cancelCase {
	t.Helper()
	p := buildPool(t)
	entry, base, env := poolCLI(t, p)
	runtime := filepath.Join(p.root, "runtime")
	bin, hooks := filepath.Join(runtime, "bin"), filepath.Join(runtime, "hooks")
	mkdir := func(dir string) {
		if err := os.MkdirAll(dir, 0700); err != nil {
			t.Fatal(err)
		}
	}
	link := func(source, target string) {
		if err := os.Link(source, target); err != nil {
			t.Fatal(err)
		}
	}
	mkdir(bin)
	mkdir(hooks)
	link(entry, filepath.Join(bin, "bbx"))
	link(p.daemon, filepath.Join(bin, "bbx-pool-daemon"))
	for _, cmd := range []string{"bbx-job-host", "bbx-git-hook"} {
		compileBBX(t, filepath.Join(bin, cmd), "./assembly/cmd/"+cmd)
	}
	for _, hook := range []string{"pre-commit", "commit-msg"} {
		link(filepath.Join(bin, "bbx-git-hook"), filepath.Join(hooks, hook))
	}
	if err := os.Symlink("/bin/sh", filepath.Join(p.root, "sh")); err != nil {
		t.Fatal(err)
	}
	c := &cancelCase{poolRun: p, cli: filepath.Join(bin, "bbx"), repo: filepath.Join(p.root, "repo"), env: env, base: base}
	t.Cleanup(func() {
		if t.Failed() && !c.hostGone() {
			t.Errorf("owned host %d survived cleanup", c.jobPID)
		}
	})
	p.setPeerReplies(t, peerReply{Mode: mode})
	t.Cleanup(func() {
		if !t.Failed() {
			p.drainClient(t)
		}
	})
	row := c.command(t, "branch", ".", "--branch", cancelBranch, "--gate=git status --porcelain", "--goal=signal")
	path, err := filepath.EvalSymlinks(row["child_wt"].(string))
	if err != nil {
		t.Fatal(err)
	}
	rel, err := filepath.Rel(c.root, path)
	if err != nil || !filepath.IsLocal(rel) || path == c.repo {
		t.Fatal("checkout outside fixture", path)
	}
	c.child = path
	return c
}

func (c *cancelCase) call(t *testing.T, dir, bin string, args ...string) []byte {
	t.Helper()
	ctx, cancel := context.WithTimeout(t.Context(), poolTestLimit)
	defer cancel()
	cmd := exec.CommandContext(ctx, bin, args...)
	cmd.Dir, cmd.Env = dir, c.env
	out, err := cmd.CombinedOutput()
	if err != nil {
		t.Fatalf("%s %v: %v %s", filepath.Base(bin), args, err, out)
	}
	return out
}

func (c *cancelCase) command(t *testing.T, args ...string) object {
	t.Helper()
	var row object
	data := c.call(t, c.repo, c.cli, args...)
	if err := json.Unmarshal(data, &row); err != nil || row["ok"] != true {
		t.Fatal(args, string(data), err)
	}
	return row
}

// The positive synchronization point is a visible, registered turn, rather
// than elapsed wall time or merely the existence of a daemon socket.
func (c *cancelCase) active(t *testing.T, role string, finished <-chan struct{}) object {
	t.Helper()
	end := time.NewTimer(poolTestLimit)
	defer end.Stop()
	for {
		if c.loadState() {
			status := c.control(t, "status")
			live, _ := status["live_turns"].([]any)
			if len(live) == 1 && live[0].(object)["turn_id"] != nil {
				row := live[0].(object)
				if row["role"] != role || status["codex"] != c.peer {
					t.Fatal("wrong turn", status)
				}
				return row
			}
		}
		select {
		case <-finished:
			t.Fatal("CLI exited before turn registration")
		case <-end.C:
			t.Fatal("no registered turn")
		case <-time.After(poolTestPoll):
		}
	}
}

func (c *cancelCase) assertStop(t *testing.T, uncertain bool) {
	t.Helper()
	data, err := os.ReadFile(filepath.Join(c.root, "calls"))
	if err != nil {
		t.Fatal(err)
	}
	methods := bytes.Fields(data)
	index := func(method string) int {
		return slices.IndexFunc(methods, func(m []byte) bool { return string(m) == method })
	}
	start, interrupt := index("turn/start"), index("turn/interrupt")
	clean, release := index("thread/backgroundTerminals/clean"), index("thread/unsubscribe")
	if start < 0 || interrupt <= start {
		t.Fatal("missing turn interruption", string(data))
	}
	expected := 0.0
	if uncertain {
		expected = 1
		if clean >= 0 || release >= 0 {
			t.Fatal("unconfirmed turn lost route", string(data))
		}
	} else if clean <= interrupt || release <= clean {
		t.Fatal("incomplete cleanup", string(data))
	}
	if after := c.control(t, "status"); after["active_turns"] != expected {
		t.Fatal(after)
	}
}

func (c *cancelCase) signal(t *testing.T, role string, want int, args ...string) object {
	t.Helper()
	ctx, cancel := context.WithTimeout(t.Context(), poolTestLimit)
	defer cancel()
	child := exec.CommandContext(ctx, c.cli, args...)
	child.Dir, child.Env = c.repo, c.env
	var stdout, stderr bytes.Buffer
	child.Stdout, child.Stderr = &stdout, &stderr
	if err := child.Start(); err != nil {
		t.Fatal(err)
	}
	finished := make(chan struct{})
	go func() { child.Wait(); close(finished) }()
	defer func() { cancel(); <-finished }()
	c.active(t, role, finished)
	if err := child.Process.Signal(syscall.SIGTERM); err != nil {
		t.Fatal(err)
	}
	<-finished
	var result object
	if err := json.Unmarshal(stdout.Bytes(), &result); err != nil || stderr.Len() != 0 || child.ProcessState.ExitCode() != want || result["exit_code"] != float64(want) || result["ok"] != false {
		t.Fatalf("exit %v, stdout %q stderr %q", child.ProcessState, stdout.String(), stderr.String())
	}
	return result
}

func TestBBXRunCancellation(t *testing.T) {
	for _, mode := range []string{"wait", "uncertain"} {
		t.Run(mode, func(t *testing.T) {
			c := newCancelCase(t, mode)
			path := filepath.Join(c.root, "init.go")
			if err := os.WriteFile(path, []byte(initCancelBatch), 0600); err != nil {
				t.Fatal(err)
			}
			setup := filepath.Join(c.root, "runtime", "bin", "initbatch")
			compileBBX(t, setup, path)
			c.call(t, c.repo, setup, c.repo, cancelBranch)
			reply := c.signal(t, "worker", 1, "run", ".", "cancel", "one")
			uncertain := mode == "uncertain"
			reason := "turn_cancelled"
			if uncertain {
				reason = "RESULT_UNKNOWN"
			}
			turn := reply["turn"].(object)
			if reply["staged"] != false || reply["attempt_state"] != "consumed" || reply["reason"] != reason || turn["exit_code"] != float64(130) ||
				turn["reason"] != "turn_cancelled" || turn["stop_unconfirmed"] != uncertain || len(turn["started_attempt_ids"].([]any)) != 1 {
				t.Fatal(reply)
			}
			c.assertStop(t, uncertain)
			state := c.command(t, "status", ".", "cancel", "one")["run"].(object)["slices"].(object)["one"].(object)
			if state["attempts_used"] != float64(1) || state["head_sha"] != c.base || len(state["rounds"].([]any)) != 1 {
				t.Fatal(state)
			}
		})
	}
}

func TestBBXReviewCancellation(t *testing.T) {
	c := newCancelCase(t, "wait")
	if err := os.CopyFS(filepath.Join(c.root, "bbx-conductor", "prompts"), os.DirFS("../../boxes/conductor/prompts")); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(c.child, "result"), []byte("change\n"), 0600); err != nil {
		t.Fatal(err)
	}
	git := filepath.Join(c.root, "git")
	c.call(t, c.child, git, "add", "result")
	c.call(t, c.child, git, "commit", "-qm", "test(example):增加样本")
	reply := c.signal(t, "review", 130, "review", ".", "--branch", cancelBranch)
	if reply["reason"] != "turn_cancelled" || reply["preflight_checks"].(object)["ok"] != true {
		t.Fatal(reply)
	}
	c.assertStop(t, false)
}

func TestBBXJobAbort(t *testing.T) {
	c := newCancelCase(t, "wait")
	submitted := c.command(t, "submit", ".", "--branch", cancelBranch, "--request-id=cancel", "--run-id=cancel", "--intent=hold", "--allow=result", "--verify-cmd=git status --porcelain")
	ticket := submitted["tickets"].([]any)[0].(object)
	lease := ticket["lease_id"].(string)
	slice := ticket["slice_id"].(string)
	defer func() {
		if t.Failed() {
			c.traceJob(t, slice)
		}
	}()
	active := c.active(t, "worker", nil)
	c.awaitBinding(t, ticket, active)
	abort := c.command(t, "abort", ".", "--branch", cancelBranch, "--lease-id", lease, "--reason=signal-test")
	if abort["state"] != "ABORTED" || abort["lease_id"] != lease || abort["turn_id"] != active["turn_id"] || abort["candidate_oid"] != nil {
		t.Fatal(abort)
	}
	if c.jobPID <= 1 || abort["job_pid"] != float64(c.jobPID) {
		t.Fatal("missing owned job PID")
	}
	if !c.hostGone() {
		t.Fatal("job host did not exit", c.jobPID)
	}
	state := c.command(t, "status", ".", "cancel", slice)["run"].(object)["slices"].(object)[slice].(object)
	if state["host_released"] != true || state["attempts_used"] != float64(1) || state["head_sha"] != c.base {
		t.Fatal(state)
	}
	c.assertStop(t, false)
}

// Signal zero only observes the host PID supplied by this fixture's own lease.
func (c *cancelCase) hostGone() bool {
	end := time.Now().Add(poolTestLimit)
	for c.jobPID > 1 && syscall.Kill(c.jobPID, 0) != syscall.ESRCH {
		if time.Now().After(end) {
			return false
		}
		time.Sleep(poolTestPoll)
	}
	return true
}

// Record the first failure without retrying the operation. Status does not
// consume the candidate or interrupt an active lease.
func (c *cancelCase) traceJob(t *testing.T, slice string) {
	ctx, cancel := context.WithTimeout(context.WithoutCancel(t.Context()), poolTestLimit)
	defer cancel()
	cmd := exec.CommandContext(ctx, c.cli, "status", ".", "cancel", slice)
	cmd.Dir, cmd.Env = c.repo, c.env
	data, err := cmd.CombinedOutput()
	t.Logf("job state after failure: %v %s", err, data)
	var result object
	if json.Unmarshal(data, &result) == nil {
		run, _ := result["run"].(object)
		slices, _ := run["slices"].(object)
		state, _ := slices[slice].(object)
		lease, _ := state["lease"].(object)
		if pid, ok := lease["job_pid"].(float64); ok {
			c.jobPID = int(pid)
		}
	}
	if data, err := os.ReadFile(filepath.Join(c.root, "calls")); err == nil {
		t.Logf("observed methods: %s", data)
	}
	if c.loadState() {
		t.Logf("pool after failure: %v", c.control(t, "status"))
	}
}

// A live pool turn precedes the OCC start acknowledgement. A successful abort
// requires a durable binding for this exact generation and charged attempt.
// Poll status only. The caller sends exactly one abort.
func (c *cancelCase) awaitBinding(t *testing.T, ticket, active object) {
	t.Helper()
	slice := ticket["slice_id"].(string)
	attempt := ticket["attempt_id"].(string)
	if active["lease_id"] != ticket["lease_id"] || active["generation"] != ticket["generation"] {
		t.Fatal("wrong visible lease", active, ticket)
	}
	end := time.Now().Add(poolTestLimit)
	for {
		state := c.command(t, "status", ".", "cancel", slice)["run"].(object)["slices"].(object)[slice].(object)
		lease := state["lease"].(object)
		if lease["state"] != "ACTIVE" || lease["lease_id"] != active["lease_id"] || lease["generation"] != active["generation"] {
			t.Fatal("lease changed before abort", lease)
		}
		rounds, _ := state["rounds"].([]any)
		if len(rounds) > 0 {
			attempts, _ := rounds[len(rounds)-1].(object)["attempt_states"].(object)
			if lease["attempt_id"] == attempt && attempts[attempt] == "started" && lease["pool_instance_id"] == active["pool_instance_id"] &&
				lease["thread_id"] == active["session_id"] && lease["turn_id"] == active["turn_id"] {
				c.jobPID = int(lease["job_pid"].(float64))
				t.Logf("bound lease %s generation %v turn %v attempt %s", lease["lease_id"], lease["generation"], lease["turn_id"], attempt)
				return
			}
		}
		if time.Now().After(end) {
			t.Fatal("no matching start confirmation", state)
		}
		time.Sleep(poolTestPoll)
	}
}
