package system_test

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"slices"
	"strconv"
	"strings"
	"testing"
	"time"
)

const (
	workflowStepTimeout = 45 * time.Second
	workflowJobTimeout  = 30 * time.Second
	workflowStatusPoll  = 100 * time.Millisecond
)

type workflowFixture struct {
	Baseline, Version, Branch, Target, Base, Gate, Goal, Protected, Result string
	InitialVersion                                                         int `json:"initial_version"`
	History                                                                []string
	Inline, Denied                                                         []object
	Cases                                                                  []struct {
		Command, Input, Phase, Code string
		Args                        []string
		Exit                        int
	}
}

type workflow struct {
	t                     *testing.T
	fixture               workflowFixture
	root, repo, bin, base string
	env                   []string
}

func workflowOK(t *testing.T, err error) {
	t.Helper()
	if err != nil {
		t.Fatal(err)
	}
}

func workflowJSON(t *testing.T, value any) string {
	t.Helper()
	data, err := json.Marshal(value)
	workflowOK(t, err)
	return string(data)
}

func workflowTree(t *testing.T) string {
	t.Helper()
	dir, err := os.MkdirTemp(os.TempDir(), "w")
	workflowOK(t, err)
	t.Cleanup(func() { workflowOK(t, os.RemoveAll(dir)) })
	tree, err := filepath.EvalSymlinks(dir)
	workflowOK(t, err)
	return tree
}

func workflowCommands(t *testing.T) string {
	root := workflowTree(t)
	bin := filepath.Join(root, "bin")
	hooks := filepath.Join(root, "hooks")
	workflowOK(t, os.Mkdir(bin, 0700))
	workflowOK(t, os.Mkdir(hooks, 0700))
	for _, name := range []string{"bbx", "bbx-job-host", "bbx-git-hook"} {
		compileBBX(t, filepath.Join(bin, name), "./assembly/cmd/"+name)
	}
	for _, name := range []string{"pre-commit", "commit-msg"} {
		workflowOK(t, os.Link(filepath.Join(bin, "bbx-git-hook"), filepath.Join(hooks, name)))
	}
	return filepath.Join(bin, "bbx")
}

func newWorkflow(t *testing.T, bin string, fixture workflowFixture) *workflow {
	t.Helper()
	root := workflowTree(t)
	home := filepath.Join(root, "home")
	repo := filepath.Join(root, "repo")
	tools := filepath.Join(root, "tools")
	for _, path := range []string{home, repo, tools} {
		workflowOK(t, os.Mkdir(path, 0700))
	}
	git, err := exec.LookPath("git")
	workflowOK(t, err)
	workflowOK(t, os.Symlink(git, filepath.Join(tools, "git")))
	// Only the ordinary POSIX verifier and Git are available. The inline
	// edits have no model capability, network endpoint or real user home.
	workflowOK(t, os.Symlink("/bin/sh", filepath.Join(tools, "sh")))
	env := isolatedProcess(home)
	env = append(env, "PATH="+tools, "GIT_CONFIG_GLOBAL="+os.DevNull, "BBX_CONFIG_DIR="+root+"/c",
		"BBX_LOG_DIR="+home+"/logs", "XDG_CACHE_HOME="+home+"/cache", "CODEX_HOME="+home+"/private",
		"CODEX_BIN="+home+"/unavailable", "BBX_PROXY_PORT=0")
	w := &workflow{t: t, fixture: fixture, root: root, repo: repo, bin: bin, env: env}
	w.git(repo, "init", "-qb", "main")
	w.git(repo, "config", "user.name", "Workflow Fixture")
	w.git(repo, "config", "user.email", "workflow@example.invalid")
	workflowOK(t, os.WriteFile(filepath.Join(repo, fixture.Protected), []byte("frozen\n"), 0644))
	w.git(repo, "add", fixture.Protected)
	w.git(repo, "commit", "-qm", "fixture")
	w.base = w.git(repo, "rev-parse", "HEAD")
	return w
}

func (w *workflow) git(repo string, args ...string) string {
	w.t.Helper()
	cmd := exec.CommandContext(w.t.Context(), "git", append([]string{"--no-replace-objects", "-C", repo}, args...)...)
	cmd.Env = w.env
	output, err := cmd.CombinedOutput()
	if err != nil {
		w.t.Fatalf("git %v: %v %s", args, err, output)
	}
	return strings.TrimSpace(string(output))
}

func (w *workflow) invoke(profile, input string, want int, command string, args ...string) object {
	w.t.Helper()
	ctx, cancel := context.WithTimeout(w.t.Context(), workflowStepTimeout)
	defer cancel()
	argv := append([]string{command, w.repo}, args...)
	cmd := exec.CommandContext(ctx, w.bin, argv...)
	cmd.Dir = w.repo
	cmd.Env = append(slices.Clone(w.env), "BBX_OUTPUT_PROFILE="+profile)
	cmd.Stdin = strings.NewReader(input)
	var output, diagnostic bytes.Buffer
	cmd.Stdout = &output
	cmd.Stderr = &diagnostic
	err := cmd.Run()
	var exit *exec.ExitError
	if err != nil && !errors.As(err, &exit) {
		w.t.Fatal(err)
	}
	var receipt object
	if cmd.ProcessState.ExitCode() != want || json.Unmarshal(output.Bytes(), &receipt) != nil || receipt["ok"] != (want == 0) {
		w.t.Fatalf("bbx %v: expected exit %d, got %d, stdout=%q stderr=%q", argv, want, cmd.ProcessState.ExitCode(), output.String(), diagnostic.String())
	}
	return receipt
}

func (w *workflow) cli(want int, command string, args ...string) object {
	w.t.Helper()
	return w.invoke("cli", "", want, command, args...)
}

func (w *workflow) branch() string {
	w.t.Helper()
	f := w.fixture
	row := w.cli(0, "branch", "--branch", f.Branch, "--goal", f.Goal, "--gate", f.Gate, "--protect", f.Protected)
	contract := row["contract"].(object)
	if row["branch"] != f.Branch || row["target_ref"] != f.Target || row["contract_version"] != float64(f.InitialVersion) || contract["goal"] != f.Goal ||
		contract["gate"] != f.Gate || contract["base_ref"] != f.Base || !reflect.DeepEqual(contract["protect"], []any{f.Protected}) {
		w.t.Fatalf("branch contract: %v", row)
	}
	wt := row["child_wt"].(string)
	physical, err := filepath.EvalSymlinks(wt)
	workflowOK(w.t, err)
	relative, err := filepath.Rel(w.root, physical)
	if err != nil || !filepath.IsLocal(relative) || physical == w.repo || filepath.Base(filepath.Dir(physical)) != "children" {
		w.t.Fatalf("unexpected branch checkout %s, root %s", wt, w.root)
	}
	if w.git(wt, "rev-parse", "HEAD") != w.base {
		w.t.Fatal("branch does not share original base")
	}
	return wt
}

func (w *workflow) assertPrimaryUnchanged() {
	w.t.Helper()
	if w.git(w.repo, "rev-parse", "HEAD") != w.base || w.git(w.repo, "status", "--porcelain") != "" {
		w.t.Fatal("primary checkout changed")
	}
	eventsDir := filepath.Join(w.root, "home", "logs", "events")
	entries, err := os.ReadDir(eventsDir)
	workflowOK(w.t, err)
	found := false
	for _, entry := range entries {
		if !strings.HasSuffix(entry.Name(), ".jsonl") || !entry.Type().IsRegular() {
			continue
		}
		found = true
		data, err := os.ReadFile(filepath.Join(eventsDir, entry.Name()))
		workflowOK(w.t, err)
		for _, line := range bytes.Split(bytes.TrimSpace(data), []byte("\n")) {
			var event object
			workflowOK(w.t, json.Unmarshal(line, &event))
			if event["component"] == "codex_runner" {
				w.t.Fatalf("inline scenario dispatched a model: %v", event)
			}
		}
	}
	if !found {
		w.t.Fatal("missing workflow event ledger")
	}
}

func (w *workflow) registrations() {
	f := w.fixture
	child := w.branch()
	opts := []string{"--branch", f.Branch, "--goal", f.Goal, "--gate", f.Gate, "--protect", f.Protected}
	same := w.cli(0, "branch", opts...)
	opts[len(opts)-1] = f.Protected + ",locked.txt"
	updated := w.cli(0, "branch", opts...)
	id, _ := same["instance_id"].(string)
	if id == "" || updated["instance_id"] != id || updated["child_wt"] != child || updated["contract_version"] != same["contract_version"].(float64)+1 {
		w.t.Fatalf("branch update %+v -> %+v", same, updated)
	}
	left := f.Branch + "--left"
	other := []string{"--branch", left, "--goal", "Deliver left", "--gate", "true"}
	row := w.cli(0, "branch", append(other, "--base", f.Branch)...)
	again := w.cli(0, "branch", other...)
	if row["instance_id"] != again["instance_id"] || again["contract"].(object)["base_ref"] != f.Target {
		w.t.Fatal(row, again)
	}
	if got := w.cli(1, "branch", append(other, "--base", "main")...); got["code"] != "BASE_BRANCH_IMMUTABLE" {
		w.t.Fatal(got)
	}
	full := w.cli(0, "status")
	current := w.invoke("mcp", "", 0, "status", "--branch", f.Branch)
	history := w.invoke("mcp", "", 0, "status", "--history")
	if full["contract_version"] != f.Version || current["contract_version"] != f.Version || len(full["branches"].([]any)) != 2 {
		w.t.Fatal(full, current)
	}
	rows := current["branches"].([]any)
	if len(rows) != 1 || rows[0].(object)["branch"] != f.Branch {
		w.t.Fatal(rows)
	}
	for _, key := range f.History {
		value, exists := full[key]
		_, leaked := current[key]
		explicit, present := history[key]
		if !exists || leaked || !present || !reflect.DeepEqual(value, explicit) {
			w.t.Fatalf("history projection %s: %v %v %v", key, full, current, history)
		}
	}
	for _, args := range [][]string{nil, {"--apply"}} {
		gc := w.cli(0, "gc", args...)
		if names, ok := gc["removed_branches"].([]any); ok && slices.Contains(names, any(f.Target)) {
			w.t.Fatal(gc)
		}
		if w.git(child, "rev-parse", "HEAD") != w.base {
			w.t.Fatal("GC removed or changed active branch")
		}
	}
	w.assertPrimaryUnchanged()
}

func (w *workflow) rejectBeforeDispatch() {
	for _, tc := range w.fixture.Cases {
		got := w.invoke("cli", tc.Input, tc.Exit, tc.Command, tc.Args...)
		if got["phase"] != tc.Phase || got["code"] != tc.Code {
			w.t.Fatalf("%s expected %s/%s got %v", tc.Command, tc.Phase, tc.Code, got)
		}
	}
	for _, path := range []string{w.fixture.Protected, "guide.md"} {
		got := w.cli(2, "submit", "--branch", w.fixture.Branch, "--request-id", "move", "--slices", workflowJSON(w.t, w.fixture.Denied), "--protect", path)
		if got["code"] != "HOST_PATH_DISALLOWED" || !strings.Contains(fmt.Sprint(got["error"]), "protected path") {
			w.t.Fatal(got)
		}
	}
	if status := w.cli(0, "status"); status["total_runs"] != float64(0) {
		w.t.Fatalf("denied input left a run: %v", status)
	}
	w.assertPrimaryUnchanged()
}

func (w *workflow) submit(id, verify string) string {
	spec := w.fixture.Inline[0]
	copySpec := object{}
	for k, v := range spec {
		copySpec[k] = v
	}
	copySpec["verify_cmd"] = verify
	row := w.cli(0, "submit", "--branch", w.fixture.Branch, "--request-id", id, "--run-id", id, "--slices", workflowJSON(w.t, []object{copySpec}))
	tickets := row["tickets"].([]any)
	if row["run_id"] != id || len(tickets) != 1 || tickets[0].(object)["slice_id"] != spec["slice_id"] {
		w.t.Fatal(row)
	}
	lease, _ := tickets[0].(object)["lease_id"].(string)
	if lease == "" {
		w.t.Fatal("missing lease", row)
	}
	return lease
}

func (w *workflow) slice(id string) object {
	run := w.cli(0, "status", id, "direct")["run"].(object)
	return run["slices"].(object)["direct"].(object)
}

func (w *workflow) wait(id string, code int) object {
	return w.cli(code, "wait", "--branch", w.fixture.Branch, "--lease-ids", id, "--timeout-sec", strconv.Itoa(int(workflowJobTimeout/time.Second)))
}

func (w *workflow) dirtyRecovery() {
	child := w.branch()
	lease := w.submit("direct", w.fixture.Gate)
	// Wait for evidence from status without claiming the candidate. A timed
	// out or failed verification is itself a test failure, never retried.
	timeout := time.NewTimer(workflowJobTimeout)
	defer timeout.Stop()
	var oid string
	for oid == "" {
		rounds, _ := w.slice("direct")["rounds"].([]any)
		if len(rounds) > 0 {
			round := rounds[len(rounds)-1].(object)
			if verification, ok := round["local_verify"].(object); ok {
				if verification["ok"] != true {
					w.t.Fatalf("verification failed %v", round)
				}
				oid, _ = round["pinned_oid"].(string)
				if oid == "" {
					w.t.Fatal("unidentified verified candidate", round)
				}
				break
			}
		}
		select {
		case <-timeout.C:
			w.t.Fatal("no verified inline candidate")
		case <-time.After(workflowStatusPoll):
		}
	}
	path := filepath.Join(child, "untracked.txt")
	workflowOK(w.t, os.WriteFile(path, []byte("keep\n"), 0600))
	if refusal := w.wait(lease, 1); refusal["code"] != "DIRTY_WORKTREE" || w.git(child, "rev-parse", "HEAD") != w.base {
		w.t.Fatal(refusal)
	}
	if data, err := os.ReadFile(path); err != nil || string(data) != "keep\n" {
		w.t.Fatal("dirty data changed", err)
	}
	workflowOK(w.t, os.Remove(path))
	result := w.wait(lease, 0)
	if result["state"] != "ABSORBED" || result["candidate_oid"] != oid || result["lease_id"] != lease || result["run_id"] != "direct" {
		w.t.Fatal(result)
	}
	if replay := w.submit("direct", w.fixture.Gate); replay != lease {
		w.t.Fatalf("idempotent replay changed lease %q to %q", lease, replay)
	}
	item := w.slice("direct")
	rounds := item["rounds"].([]any)
	if item["attempts_used"] != float64(0) || len(rounds) != 1 || rounds[0].(object)["join_verify"].(object)["ok"] != true {
		w.t.Fatal(item)
	}
	if text, err := os.ReadFile(filepath.Join(child, "result")); err != nil || string(text) != w.fixture.Result {
		w.t.Fatal("wrong output", string(text), err)
	}
	w.assertPrimaryUnchanged()
}

func (w *workflow) repair() {
	child := w.branch()
	const id = "repair"
	lease := w.submit(id, "test -s missing")
	failed := w.wait(lease, 1)
	if failed["state"] != "ESCALATED" || failed["reason"] != "VERIFY_NONZERO_EXIT" {
		w.t.Fatal(failed)
	}
	before := w.slice(id)
	round := before["rounds"].([]any)[0].(object)
	if round["local_verify"].(object)["ok"] != false || before["attempts_used"] != float64(0) {
		w.t.Fatal(before)
	}
	current := w.invoke("cli", workflowJSON(w.t, object{"verify_cmd": w.fixture.Gate}), 0, "update-spec", id, "direct", "--patch", "-")
	if current["spec_version"] != round["spec_version"].(float64)+1 || current["spec"].(object)["verify_cmd"] != w.fixture.Gate {
		w.t.Fatal(current)
	}
	pending := w.slice(id)
	stale := w.cli(1, "reverify", id, "direct", "--auto-stage", "--expect-round", "99")
	if stale["phase"] != "round" || stale["code"] != "ROUND_CONFLICT" || !reflect.DeepEqual(w.slice(id), pending) {
		w.t.Fatal("conflict changed candidate", stale)
	}
	good := w.cli(0, "reverify", id, "direct", "--auto-stage", "--expect-round", "1")
	if good["round_id"] != "r2" || good["staged"] != true || good["staged_oid"] != round["pinned_oid"] {
		w.t.Fatal(good, round)
	}
	staged := w.slice(id)
	duplicate := w.cli(1, "reverify", id, "direct", "--expect-round", "1")
	if !reflect.DeepEqual(w.slice(id), staged) {
		w.t.Fatal("duplicate reverify changed staged work", duplicate)
	}
	withdrawn := w.cli(0, "recast", id, "direct", "--reason", "Replace approach")
	after := w.slice(id)
	if withdrawn["old_staged_oid"] != good["staged_oid"] || after["head_sha"] != w.base || after["generation"] != staged["generation"].(float64)+1 ||
		!reflect.DeepEqual(staged["rounds"], after["rounds"]) || after["attempts_used"] != float64(0) || w.git(child, "rev-parse", "HEAD") != w.base {
		w.t.Fatalf("lost recast evidence: %v %v %v", withdrawn, staged, after)
	}
	w.assertPrimaryUnchanged()
}

func TestBBXWorkflow(t *testing.T) {
	var fixture workflowFixture
	readBaseline(t, "workflow", &fixture)
	if fixture.Baseline != originalBBX || len(fixture.Cases) == 0 || len(fixture.Inline) != 1 || len(fixture.Denied) != 1 {
		t.Fatal("incomplete workflow baseline")
	}
	bin := workflowCommands(t)
	for _, tc := range []struct {
		name string
		run  func(*workflow)
	}{
		{"registration_history_gc", (*workflow).registrations},
		{"protected_paths_and_errors", (*workflow).rejectBeforeDispatch},
		{"dirty_retains_candidate", (*workflow).dirtyRecovery},
		{"inline_reverify_and_recast", (*workflow).repair},
	} {
		t.Run(tc.name, func(t *testing.T) { tc.run(newWorkflow(t, bin, fixture)) })
	}
}
